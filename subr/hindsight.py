"""Optional Hindsight adapter — disabled by default, strictly opt-in.

The canonical memory is the local SQLite row; Hindsight banks are derived
remote indexes exactly like the FTS5 table is a derived local one. Nothing
remote is ever consulted for truth: recall returns candidate lesson ids that
resolve against canonical rows through the same verification gate as every
other source, and publication is a best-effort mirror that never blocks or
uncommits local evidence.

Data boundaries, per spec: the service must be local — the base URL host is
validated as loopback or private-network space, the declared inference and
embedding providers must be local-only, and every call is time-bounded. One
honest limitation, documented rather than hidden: the service deliberately
never discloses its actual LLM provider through the API, so subr cannot
independently probe what model the service really uses. What the gate CAN
verify is enforced here — reachability, locality of the configured endpoint,
and the operator's declared provider being in the local-only set. The
declaration is the operator's attestation; enabling without it is refused.
"""

import hashlib
import http.client
import ipaddress
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request

from .taskstore import write_transaction

# the only inference providers whose execution is local by construction.
# anything else — including custom provider strings, whose locality cannot be
# validated — is refused at the boundary. "none" disables extraction entirely,
# which is trivially local
LOCAL_LLM_PROVIDERS = frozenset({"ollama", "lmstudio", "llamacpp", "none"})
LOCAL_EMBEDDING_PROVIDERS = frozenset({"local", "onnx", "none"})

DEFAULT_TIMEOUT_SECONDS = 5
MAX_TIMEOUT_SECONDS = 30

# durable scopes are mirrored remotely; task lessons are ephemeral working
# memory — they consolidate into repository scope at task completion, and
# publishing them would expose narrow-scope content wider than its lifetime
# justifies. withdrawal cleanup still covers every bank a lesson ever occupied
DURABLE_SCOPES = frozenset({"repository", "workspace", "global"})


class HindsightError(Exception):
    """A bounded adapter failure. kind is one of timeout/connection/http/
    invalid/config — recall degrades on every one of them, publication records
    them and retries later. Never fatal to local memory work. The HTTP status
    is structural, never scraped from text: a document id containing '404'
    must not masquerade as a missing-bank answer."""

    def __init__(self, kind, detail, status=None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.status = status


# --- configuration and the data boundary --------------------------------------


def _normalize_hindsight_config(hcfg):
    """One normalization for every activation path — config-file and policy
    both feed through here, so the two can never diverge on defaults or
    coercion. Presence is not enablement: validate_config decides whether the
    normalized declaration may activate."""
    return {
        "base_url": str(hcfg.get("base_url") or "http://127.0.0.1:8888").rstrip("/"),
        "timeout_seconds": hcfg.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS),
        "llm_provider": str(hcfg.get("llm_provider") or "").strip().lower(),
        "embeddings_provider": str(hcfg.get("embeddings_provider") or "local").strip().lower(),
    }


def load_hindsight_config(cfg):
    """The adapter configuration from orchestration.hindsight, or None when
    absent or disabled. Enablement is strict: config json carries real
    booleans, and a truthy string like 'false' must never activate a data
    boundary by accident."""
    hcfg = ((cfg or {}).get("orchestration") or {}).get("hindsight")
    if not isinstance(hcfg, dict) or hcfg.get("enabled") is not True:
        return None
    return _normalize_hindsight_config(hcfg)


def _host_is_local(host):
    """Loopback or private/link-local only. The spec's 'configured local
    service' boundary means memory content never transits a public network:
    private address space keeps it inside the operator's own infrastructure,
    and anything else — a public IP, a bare hostname that resolves who-knows-
    where — is refused rather than resolved-and-hoped."""
    if not host:
        return False
    host = host.strip().lower().split("%")[0]  # strip any ipv6 zone id
    if host in ("localhost", "localhost."):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        # a bare hostname is unverifiable without resolution, and resolving it
        # here would both leak and trust dns — refused, not resolved-and-hoped
        return False
    if getattr(addr, "ipv4_mapped", None) is not None:
        # ::ffff:8.8.8.8 is the public v4 it maps to, whatever v6 wrapping says —
        # and older python point releases misclassified the mapped forms
        addr = addr.ipv4_mapped
    return addr.is_loopback or addr.is_private or addr.is_link_local



def validate_config(hcfg):
    """Validate a loaded adapter config. Returns a list of problems; empty
    means the declaration may activate. Every check is a data-boundary check:
    a failure here means the adapter stays inactive no matter what the
    operator enabled, because the boundary is the spec, not the preference."""
    problems = []
    url = hcfg.get("base_url") or ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        parts = None
    if parts is None or parts.scheme not in ("http", "https"):
        problems.append(f"base_url {url!r} must be a parseable http(s) URL")
    else:
        # authority anatomy is boundary anatomy: userinfo like
        # 'http://localhost:x@8.8.8.8' parses host as the part after '@' — an
        # operator typo or a crafted config must never become an egress path
        # to a public endpoint wearing a loopback costume. urlsplit is the
        # only honest parse; string splitting guesses wrong on exactly the
        # adversarial shapes that matter here
        if parts.username is not None or parts.password is not None:
            problems.append("base_url must not carry userinfo — the authority component is "
                            "the boundary, and userinfo exists exactly to disguise it")
        if parts.query or parts.fragment:
            problems.append("base_url must be a bare service root — no query or fragment")
        try:
            parts.port  # urlsplit raises ValueError here for malformed ports, not at parse time
        except ValueError:
            problems.append(f"base_url {url!r} carries a malformed port")
        try:
            host = parts.hostname
        except ValueError:
            # urlsplit on every supported python validates brackets at parse
            # time, but the property-access raise was the historic behavior —
            # the problems-not-tracebacks contract does not depend on which
            # urllib internals version happens to be underneath
            problems.append(f"base_url {url!r} carries a malformed host")
        else:
            if not host:
                # an absent host is not a malformed one: 'http://' parses
                # cleanly with hostname None, and silently skipping the
                # locality check would validate a boundary with no boundary
                problems.append(f"base_url {url!r} carries no host — nothing to verify as local")
            elif not _host_is_local(host):
                problems.append(
                    f"base_url host {host!r} is not loopback or private network space — "
                    "the spec requires a local service; memory content never transits a public network")
    if hcfg.get("llm_provider") not in LOCAL_LLM_PROVIDERS:
        problems.append(
            f"llm_provider {hcfg.get('llm_provider')!r} is not a declared local provider "
            f"({', '.join(sorted(LOCAL_LLM_PROVIDERS))}) — local inference is mandatory, and the "
            "service never discloses its real provider through the API, so the declaration "
            "is the attestation the boundary stands on")
    if hcfg.get("embeddings_provider") not in LOCAL_EMBEDDING_PROVIDERS:
        problems.append(
            f"embeddings_provider {hcfg.get('embeddings_provider')!r} is not local — "
            "embeddings run inside the operator's infrastructure or not at all")
    timeout = hcfg.get("timeout_seconds")
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 1 <= timeout <= MAX_TIMEOUT_SECONDS):
        # bool is int in python — True would silently become a one-second
        # timeout without the explicit rejection
        problems.append(f"timeout_seconds must be a finite number in 1..{MAX_TIMEOUT_SECONDS} — calls are bounded")
    return problems


# --- bank provisioning: separate banks per scope, never widened tags ----------


def bank_for_scope(scope, scope_key):
    """The isolated bank for one scope instance. Isolation is structural —
    separate banks, never tags on a shared bank — because tag-filtered recall
    is one missed filter away from cross-project leakage, while a bank the
    query never touches cannot leak at all. Keys are hashed for charset
    safety and uniform length; the hash is stable, which is what idempotent
    publication and withdrawal cleanup stand on."""
    if scope == "global":
        return "subr-global"
    digest = hashlib.sha256(str(scope_key).encode("utf-8")).hexdigest()[:16]
    if scope == "repository":
        return f"subr-repo-{digest}"
    if scope == "workspace":
        return f"subr-ws-{digest}"
    raise HindsightError("config", f"scope {scope!r} has no durable bank — "
                         "task lessons are ephemeral and never published")


# --- the bounded HTTP client seam ----------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirects are never legitimate for this API: the validated boundary is
    exactly one host, and a 30x answer either means a misconfigured service or
    an attempt to move memory content somewhere the boundary never validated.
    Refusing the redirect turns it into an ordinary HTTPError — degradation,
    never diversion."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _bounded_opener():
    # ProxyHandler({}) severs the environment: http_proxy-style variables must
    # never carry memory content off the validated host through a middlebox.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class HindsightClient:
    """Stdlib-only HTTP client for the service. Every call is time-bounded and
    every failure is a HindsightError — the caller's degradation decision is
    never entangled with urllib exception anatomy. Tests substitute this seam
    wholesale; no test ever needs a live service."""

    def __init__(self, base_url, timeout_seconds=DEFAULT_TIMEOUT_SECONDS):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout_seconds
        self._opener = _bounded_opener()

    def _request(self, method, path, payload=None):
        url = f"{self.base_url}{path}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        try:
            req = urllib.request.Request(url, data=body, method=method)
            if body is not None:
                req.add_header("Content-Type", "application/json")
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            # the error object owns the response stream — close it before
            # re-raising or every routine 404 (a never-written bank is normal
            # operation) leaks a socket until garbage collection
            detail = f"{method} {path}: status {exc.code}"
            status = exc.code
            exc.close()
            raise HindsightError("http", detail, status=status) from exc
        except urllib.error.URLError as exc:
            reason = str(getattr(exc, "reason", exc))
            kind = "timeout" if "timed out" in reason.lower() else "connection"
            raise HindsightError(kind, f"{method} {path}: {reason}") from exc
        except http.client.HTTPException as exc:
            # truncated bodies (IncompleteRead) and malformed status lines do
            # not inherit from OSError or URLError — without this catch they
            # escaped the degradation boundary as raw tracebacks, crashing
            # recall instead of falling back to the local chain
            raise HindsightError("connection", f"{method} {path}: malformed or truncated "
                                 f"HTTP response: {exc}") from exc
        except TimeoutError as exc:
            raise HindsightError("timeout", f"{method} {path}: timed out") from exc
        except OSError as exc:
            raise HindsightError("connection", f"{method} {path}: {exc}") from exc
        except ValueError as exc:
            raise HindsightError("invalid", f"{method} {path}: {exc}") from exc
        try:
            return json.loads(raw.decode("utf-8")) if raw.strip() else {}
        except (ValueError, UnicodeDecodeError) as exc:
            raise HindsightError("invalid", f"{method} {path}: response is not valid JSON") from exc

    def health(self):
        """Readiness probe — the service and its database. Returns the parsed
        body on success; any failure raises."""
        return self._request("GET", "/health/ready")

    def retain(self, bank, content, document_id, metadata=None, timestamp=None):
        """Synchronous retain with document_id upsert — the idempotency
        primitive: same document id replaces the previous version, so a retry
        never duplicates. Content is never stored verbatim by the service; the
        extracted facts link back through document_id, which is the whole of
        the candidate-resolution design."""
        item = {"content": content, "document_id": document_id}
        if metadata:
            item["metadata"] = {str(k): str(v) for k, v in metadata.items()}
        if timestamp:
            item["timestamp"] = timestamp
        out = self._request("POST", f"/v1/default/banks/{bank}/memories",
                            {"items": [item], "async": False})
        if not isinstance(out, dict) or out.get("success") is not True:
            raise HindsightError("invalid", f"retain into {bank}: response not a success object")
        return out

    def recall(self, bank, query, max_tokens=4096):
        """Multi-strategy recall. Returns the results list; shape-validated
        here so downstream never parses wire anatomy."""
        out = self._request("POST", f"/v1/default/banks/{bank}/memories/recall",
                            {"query": query, "max_tokens": max_tokens,
                             # observations are service-synthesized consolidations
                             # across documents — they carry no single-document
                             # linkage, so they can never resolve to a canonical
                             # lesson. asking for them would burn retrieval budget
                             # on structurally unresolvable noise
                             "types": ["world", "experience"]})
        if not isinstance(out, dict) or not isinstance(out.get("results"), list):
            raise HindsightError("invalid", f"recall from {bank}: response missing results list")
        return out["results"]

    def delete_document(self, bank, document_id):
        """Delete one document with cascade (memory units, links, observations)
        — the withdrawal-cleanup primitive. A missing document is success for
        idempotency purposes at the reconcile layer, which treats deletion
        errors as retryable and absence as done."""
        quoted = urllib.parse.quote(str(document_id), safe="")
        return self._request("DELETE", f"/v1/default/banks/{bank}/documents/{quoted}")


# --- the adapter: config + client + per-process health cache -------------------


class HindsightAdapter:
    """The active adapter bundle passed into memory operations. Activation is
    fail-closed: invalid config never activates, and an unreachable service
    degrades every operation rather than blocking local memory work. Health
    is probed once per adapter instance (one per command process) — enough
    for a local service, and a failed operation is itself the degradation
    signal regardless."""

    def __init__(self, hcfg, client=None):
        self.config = hcfg
        self.client = client or HindsightClient(hcfg["base_url"], hcfg["timeout_seconds"])
        self._health = None  # cached probe outcome: True or the HindsightError

    @classmethod
    def from_config(cls, cfg, client=None):
        """Build the active adapter from full config, or None when disabled or
        invalid — callers never branch on validation themselves."""
        hcfg = load_hindsight_config(cfg)
        if hcfg is None or validate_config(hcfg):
            return None
        return cls(hcfg, client=client)

    def healthy(self):
        """Bounded readiness probe. Only success is cached: pinning a failure
        would freeze a recovered service out for the rest of the process,
        while probing a down service is cheap (refused connections fail fast
        and every call is time-bounded anyway). A service that dies mid-
        command degrades at the failing operation either way — the honest
        signal is the operation, not the cache."""
        if self._health is not True:
            try:
                self.client.health()
                self._health = True
            except HindsightError as exc:
                self._health = exc
        return self._health is True

    def health_error(self):
        if self._health is not True:
            self.healthy()
        return None if self._health is True else str(self._health)


def verification_report(cfg, client=None):
    """The 4.1 gate as an operator-facing report: every boundary check with
    its outcome, so enabling is an informed act rather than a flag flip.
    Never raises — a report full of failures is a valid report."""
    report = {"ok": False, "checks": []}

    def check(name, ok, detail):
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        return ok

    # inspection never depends on enablement: the operator writes the
    # declaration, verifies boundary and reachability HERE, and only then
    # flips enabled — a report that required the flag first would make
    # enabling a blind act, which is backwards. 'enabled' is its own check so
    # the report says exactly what stands between the declaration and duty
    raw = ((cfg or {}).get("orchestration") or {}).get("hindsight")
    if not isinstance(raw, dict):
        check("configured", False, "orchestration.hindsight is absent — nothing to verify")
        return report
    check("configured", True, "adapter declaration present")
    check("enabled", raw.get("enabled") is True,
          "enabled is true — the adapter may activate" if raw.get("enabled") is True else
          "enabled is not true — boundary checks below verify what enabling would mean; "
          "the adapter stays inactive until the flag flips")
    hcfg = _normalize_hindsight_config(raw)
    problems = validate_config(hcfg)
    boundary_ok = check("data-boundary", not problems,
                        "; ".join(problems) if problems else
                        "endpoint is local, declared inference and embeddings are local-only, calls bounded")
    probe_ok = False
    if boundary_ok:
        probe = client or HindsightClient(hcfg["base_url"], hcfg["timeout_seconds"])
        try:
            probe.health()
            probe_ok = True
        except HindsightError as exc:
            check("service-reachable", False, str(exc))
        if probe_ok:
            check("service-reachable", True, "readiness probe passed — service and its database are up")
    check("bank-isolation", boundary_ok,
          "separate banks per scope instance, derived deterministically from scope keys; "
          "no tags are ever written or queried — widening through tags is structurally impossible")
    provider_local = hcfg["llm_provider"] in LOCAL_LLM_PROVIDERS
    attestation_detail = (
        f"operator-declared llm_provider={hcfg['llm_provider']!r} is local-only; the service "
        "never discloses its real provider through the API, so this declaration is the "
        "attestation — verify the service environment matches it" if provider_local else
        f"operator-declared llm_provider={hcfg['llm_provider']!r} is NOT in the local-only "
        f"allowlist ({', '.join(sorted(LOCAL_LLM_PROVIDERS))}) — the declaration is the "
        "attestation the boundary stands on, and this one attests to non-local inference")
    check("inference-attestation", boundary_ok and provider_local, attestation_detail)
    report["ok"] = bool(report["checks"]) and all(c["ok"] for c in report["checks"])
    return report



def adapter_from_policy(pol, client=None):
    """The active adapter for a loaded policy, or None. Validation is the
    fail-closed gate: an invalid declaration never activates no matter what
    it asserts, because the data boundary is the spec, not the preference."""
    hcfg = (pol or {}).get("hindsight")
    if not isinstance(hcfg, dict) or hcfg.get("enabled") is not True:
        return None
    normalized = _normalize_hindsight_config(hcfg)
    if validate_config(normalized):
        return None
    return HindsightAdapter(normalized, client=client)


def reconcile_best_effort(db, adapter):
    """Publication reconciliation that never breaks the command it follows —
    same contract as consolidation: remote trouble and local bookkeeping
    trouble both degrade to a report line rather than a failed mutation that
    already committed. Returns the report dict with an added error key when
    the pass itself degraded."""
    try:
        return reconcile_publications(db, adapter)
    except Exception as exc:  # deliberately broad — see contract above
        return {"published": [], "republished": [], "cleaned": [], "failed": [],
                "skipped": True, "detail": f"reconciliation degraded: {exc}"}


# --- recall candidates: remote retrieval, local truth -------------------------


def recall_candidates(adapter, applicable, query_text):
    """Candidate lesson ids from the remote banks, in ranked order.

    Returns (candidates, error). Candidates are (document_id, relevance) pairs
    — relevance is the service's ordinal rank within its bank, lower better.
    The remote service is a candidate producer only: ids resolve against
    canonical rows downstream through the same verification gate as FTS5 hits,
    so foreign, withdrawn or unverifiable content is filtered identically no
    matter which index produced it.

    Degradation is all-or-nothing by design: a partial remote picture (one
    bank answering, another timing out) is incoherent evidence about what
    memory holds, and the spec's fallback exists exactly for this — any bank
    failure or malformed response degrades the whole retrieval to the local
    chain, which never depends on the network at all."""
    if not adapter.healthy():
        return None, HindsightError("connection",
                                    adapter.health_error() or "service unreachable")
    # durable scopes only, narrowest first — task lessons are never published,
    # so there is never a task bank to query
    ordered_scopes = sorted(
        ((scope, key) for scope, key in applicable if scope in DURABLE_SCOPES),
        key=lambda pair: {"repository": 0, "workspace": 1, "global": 2}[pair[0]])
    best = {}  # document_id -> best (lowest) relevance position across banks
    for scope, key in ordered_scopes:
        bank = bank_for_scope(scope, key)
        try:
            results = adapter.client.recall(bank, query_text)
        except HindsightError as exc:
            if exc.kind == "http" and exc.status == 404:
                # banks auto-create on first WRITE, so a bank that does not
                # exist yet is empty memory, not an outage — the service
                # answered, which proves it is up; treating absence as failure
                # would degrade every recall until the first publication
                continue
            return None, exc
        if not isinstance(results, list):
            # defense in depth: the client seam shape-validates already, but a
            # substituted or future client must never let a bare string iterate
            # into character-entries and masquerade as a wire violation downstream
            return None, HindsightError(
                "invalid", f"recall from {bank}: results payload is not a list")
        for position, entry in enumerate(results):
            if not isinstance(entry, dict):
                return None, HindsightError(
                    "invalid", f"recall from {bank}: result entry is not an object")
            docid = entry.get("document_id")
            if not isinstance(docid, str) or not docid.strip():
                # content without document linkage cannot resolve to a canonical
                # row at all — foreign noise, not a wire violation; it simply
                # never becomes a candidate
                continue
            if docid not in best or position < best[docid]:
                best[docid] = position
    candidates = sorted(best.items(), key=lambda pair: (pair[1], pair[0]))
    return candidates, None


# --- publication: idempotent mirroring after local commit ----------------------


def _publication_rows(db):
    rows = db.execute("SELECT * FROM remote_publications").fetchall()
    return {row["lesson_id"]: row for row in rows}


def _detail_loads(row):
    if row is None or not row["detail"]:
        return {}
    try:
        out = json.loads(row["detail"])
        return out if isinstance(out, dict) else {}
    except ValueError:
        return {}


def _upsert_publication(db, lesson_id, bank, state, version, detail, now):
    # one transaction per upsert: reconciliation interleaves network calls
    # with bookkeeping, so holding one lock across the pass would block every
    # other writer for the duration of remote latency. per-row atomicity is
    # sufficient because the pass is idempotent — a crash mid-pass simply
    # rederives the remainder next time
    with write_transaction(db):
        db.execute(
            """INSERT INTO remote_publications
                (lesson_id, bank, state, published_version, detail, created_ts, updated_ts)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(lesson_id) DO UPDATE SET
                bank=excluded.bank, state=excluded.state,
                published_version=excluded.published_version,
                detail=excluded.detail, updated_ts=excluded.updated_ts""",
            (lesson_id, bank, state, version, detail, now, now))


def _delete_document_tolerant(client, bank, document_id):
    """Idempotent deletion: a missing document is the desired end state, not
    an error — cleanup retries depend on this being safe to repeat."""
    try:
        client.delete_document(bank, document_id)
        return None
    except HindsightError as exc:
        if exc.kind == "http" and exc.status == 404:
            return None
        return str(exc)


def _reached_banks(db, lesson):
    """Every bank the lesson could occupy, derived from canonical history:
    the publication row's bank is where the adapter actually wrote; the
    lesson's own canonical scope is where a publish would have targeted even
    when the bookkeeping row is absent (the crash window between a successful
    retain and the upsert commit is narrow but real, and withdrawal must
    never orphan a copy because bookkeeping was lost); promotion target keys
    carry where approved hops reached. The union is the honest cleanup set —
    best-effort deletion anywhere else would be guesswork, and deletion is
    idempotent, so a bank never written costs one harmless 404."""
    banks = set()
    pub = db.execute("SELECT bank FROM remote_publications WHERE lesson_id=?",
                     (lesson["id"],)).fetchone()
    if pub is not None:
        banks.add(pub["bank"])
    if lesson["scope"] in DURABLE_SCOPES and lesson["scope_key"]:
        banks.add(bank_for_scope(lesson["scope"], lesson["scope_key"]))
    hops = db.execute(
        """SELECT DISTINCT to_scope, target_key FROM promotions
            WHERE lesson_id=? AND status='approved' AND target_key IS NOT NULL""",
        (lesson["id"],)).fetchall()
    for hop in hops:
        if hop["to_scope"] in DURABLE_SCOPES:
            banks.add(bank_for_scope(hop["to_scope"], hop["target_key"]))
    detail = _detail_loads(db.execute(
        "SELECT detail FROM remote_publications WHERE lesson_id=?",
        (lesson["id"],)).fetchone())
    for stale in detail.get("cleanup_pending") or []:
        banks.add(stale)
    banks.discard(None)
    return banks


def reconcile_publications(db, adapter, now=None):
    """Diff canonical lesson state against the remote mirror and execute it.

    Fully derived: work items come from comparing lessons rows to publication
    bookkeeping, never from in-transaction hooks — a crash anywhere leaves
    canonical state authoritative and the next pass simply rederives what is
    owed. Publication mirrors recall eligibility exactly: active, evidence-
    backed lessons in durable scopes only. Retries use the same lesson id as
    the document id, and the service's document upsert makes that idempotent.

    Never raises on adapter failure — remote trouble is recorded, never
    propagated into local memory work."""
    now = time.time() if now is None else now
    report = {"published": [], "republished": [], "cleaned": [], "failed": [],
              "skipped": False, "detail": None}
    if not adapter.healthy():
        report["skipped"] = True
        report["detail"] = f"service unreachable — nothing published or cleaned: {adapter.health_error()}"
        return report
    client = adapter.client
    pubs = _publication_rows(db)
    lessons = db.execute("SELECT * FROM lessons").fetchall()
    for les in lessons:
        eligible = (les["status"] == "active" and les["evidence_ref"]
                    and str(les["evidence_ref"]).strip() and les["scope"] in DURABLE_SCOPES)
        pub = pubs.get(les["id"])
        if les["status"] == "withdrawn":
            # cleanup owes every bank the lesson could ever have reached — even
            # with no bookkeeping row at all: the crash window between a
            # successful retain and the upsert commit is narrow but real, and
            # deletion is idempotent, so deriving the canonical banks costs at
            # most harmless 404s for copies that never existed
            if pub is None or pub["state"] != "withdrawn":
                reached = _reached_banks(db, les)
                if pub is None and not reached:
                    # never published, never promoted — withdrawal owes no remote
                    # work and no bookkeeping row: nothing was ever mirrored
                    continue
                errors = []
                for bank in sorted(reached):
                    err = _delete_document_tolerant(client, bank, les["id"])
                    if err:
                        errors.append(f"{bank}: {err}")
                # with no bookkeeping row the canonical bank stands in for the
                # record — the row exists so later passes know cleanup completed
                pub_bank = pub["bank"] if pub is not None else bank_for_scope(
                    les["scope"], les["scope_key"]) if les["scope"] in DURABLE_SCOPES else "unknown"
                pub_state = pub["state"] if pub is not None else "failed"
                pub_version = pub["published_version"] if pub is not None else None
                if errors:
                    report["failed"].append(les["id"])
                    # merge, never overwrite: cleanup_pending banks recorded by
                    # earlier re-banking passes are the ONLY derivation of those
                    # copies — dropping them here would orphan remote content of
                    # a withdrawn lesson permanently, which is exactly what the
                    # cleanup contract exists to prevent
                    detail = dict(_detail_loads(pub))
                    detail["cleanup_error"] = "; ".join(errors)
                    _upsert_publication(db, les["id"], pub_bank, pub_state,
                                        pub_version, json.dumps(detail), now)
                else:
                    report["cleaned"].append(les["id"])
                    _upsert_publication(db, les["id"], pub_bank, "withdrawn",
                                        pub_version, None, now)
            continue
        if not eligible:
            # candidates and task-scope lessons are never mirrored — the remote
            # copy must mirror recall eligibility exactly, and unverified or
            # ephemeral knowledge has no place in a durable index
            continue
        expected = bank_for_scope(les["scope"], les["scope_key"])
        stale_banks = []
        needs_publish = pub is None
        if pub is not None:
            detail = _detail_loads(pub)
            stale_banks = list(detail.get("cleanup_pending") or [])
            if pub["bank"] != expected:
                stale_banks.append(pub["bank"])
                needs_publish = True
            elif pub["state"] == "failed":
                needs_publish = True
            elif pub["published_version"] is None or pub["published_version"] < les["version"]:
                # stale version: the canonical row moved since the mirror did —
                # the mirror is derived and always re-synced, never trusted
                needs_publish = True
        if not needs_publish and not stale_banks:
            continue
        if needs_publish:
            try:
                client.retain(expected, les["content"], les["id"],
                              metadata={"lesson_id": les["id"], "kind": les["kind"] or "",
                                        "scope": les["scope"]},
                              timestamp=iso_utc(les["created_ts"]))
                first_time = pub is None
                (report["published"] if first_time else report["republished"]).append(les["id"])
                pub_state, pub_version = "published", les["version"]
                pub_error = None
            except HindsightError as exc:
                report["failed"].append(les["id"])
                pub_state, pub_version = "failed", (pub["published_version"] if pub else None)
                pub_error = str(exc)
            # retry any cleanup owed by earlier passes plus this pass's re-banking
            remaining = []
            for stale in dict.fromkeys(stale_banks):
                if pub_error is None:
                    err = _delete_document_tolerant(client, stale, les["id"])
                    if err:
                        remaining.append(stale)
                else:
                    remaining.append(stale)
            detail = {}
            if pub_error:
                detail["error"] = pub_error
            if remaining:
                detail["cleanup_pending"] = remaining
                if les["id"] not in report["failed"]:
                    report["failed"].append(les["id"])
            _upsert_publication(db, les["id"], expected, pub_state, pub_version,
                                json.dumps(detail) if detail else None, now)
        elif stale_banks:
            remaining = []
            for stale in dict.fromkeys(stale_banks):
                err = _delete_document_tolerant(client, stale, les["id"])
                if err:
                    remaining.append(stale)
            detail = {"cleanup_pending": remaining} if remaining else None
            if remaining and les["id"] not in report["failed"]:
                # copies left behind anywhere means the mirror is owed work —
                # the pass reports failure honestly so publish exits nonzero
                report["failed"].append(les["id"])
            _upsert_publication(db, les["id"], pub["bank"], pub["state"],
                                pub["published_version"],
                                json.dumps(detail) if detail else None, now)
    return report


def iso_utc(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
