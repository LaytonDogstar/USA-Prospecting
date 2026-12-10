"""Apollo.io API v1 client, read-only and budgeted.

Apollo is a licensed contact database: it holds names, current job titles, LinkedIn profile links and work emails
under its own data licences, so the app never visits LinkedIn itself. The key (APOLLO_API_KEY, in Railway only) may
be a master key, so this client allows a fixed list of read-only endpoints and nothing else: it cannot create
contacts, run sequences or change the Apollo account, whatever the key allows.

Credits: People API Search is free (names with obfuscated last names and titles, no emails); People Enrichment
(people/match) costs 1 credit when it returns data (phones and personal emails are never requested). The budget
"apollo" (units = credits) is checked before each paid call and recorded after it.
"""
import os
import time

import httpx

from .. import budget

BASE = "https://api.apollo.io/api/v1"
MATCH_CREDITS = 1.0
# the only calls this client makes (method, path): reads, never writes
ALLOWED = {("GET", "auth/health"), ("GET", "users/api_profile"), ("POST", "mixed_people/api_search"),
           ("POST", "people/match")}
# Apollo's email_status → the app's (valid | accept_all | unknown | none)
EMAIL_STATUS = {"verified": "valid", "unverified": "unknown", "likely to engage": "unknown", "guessed": "unknown",
                "extrapolated": "unknown", "unavailable": "none"}


class ApolloError(Exception):
    pass


class ApolloClient:
    def __init__(self, s, api_key: str | None = None, job_run_id: int | None = None, market: str = "US",
                 http: httpx.Client | None = None):
        self.s, self.market, self.job_run_id = s, market, job_run_id
        self.key = api_key or os.environ.get("APOLLO_API_KEY")
        if not self.key:
            raise ApolloError("APOLLO_API_KEY is not set")
        self.http = http or httpx.Client(timeout=60)

    def _call(self, method: str, path: str, params: dict | None = None, credits: float = 0,
              send: str = "both") -> dict:
        if (method, path) not in ALLOWED:
            raise ApolloError(f"Apollo {method} {path} is not an allowed (read-only) call")
        if credits:
            budget.check(self.s, "apollo", credits, market=self.market)
        headers = {"x-api-key": self.key, "Cache-Control": "no-cache", "accept": "application/json"}
        for attempt in range(3):
            if method == "GET":
                r = self.http.get(f"{BASE}/{path}", params=params or {}, headers=headers)
            else:  # Apollo documents these as query parameters on a POST; the same values go in the body too
                r = self.http.post(f"{BASE}/{path}", params=(params or {}) if send in ("both", "query") else {},
                                   json=(params or {}) if send in ("both", "json") else None, headers=headers)
            if r.status_code == 429 and attempt < 2:
                wait = r.headers.get("retry-after")
                time.sleep(min(60.0, float(wait)) if wait and wait.replace(".", "", 1).isdigit() else 60.0)
                continue
            break
        if r.status_code in (401, 403):
            code = ""
            try:
                code = (r.json().get("error_details") or {}).get("code") or r.json().get("error") or ""
            except ValueError:
                pass
            raise ApolloError(f"Apollo refused the request ({r.status_code} {code}): check APOLLO_API_KEY, its "
                              "access to this endpoint and the plan")
        if r.status_code == 429:
            raise ApolloError("Apollo rate limit reached")
        if r.status_code >= 400:
            raise ApolloError(f"Apollo error {r.status_code}: {r.text[:300]}")
        data = r.json()
        if credits:
            budget.record(self.s, "apollo", credits, 0, self.job_run_id, market=self.market)
        return data

    def health(self) -> dict:
        """Free: {'healthy': true, 'is_logged_in': true} when the key works."""
        return self._call("GET", "auth/health")

    def profile(self) -> dict:
        """Free: the key's user and the team's credit usage."""
        return self._call("GET", "users/api_profile", {"include_credit_usage": "true"})

    def search_people(self, domain: str, per_page: int = 100, send: str = "query") -> list[dict]:
        """Free: people Apollo lists at a company website (current titles; last names obfuscated, no emails)."""
        data = self._call("POST", "mixed_people/api_search",
                          {"q_organization_domains_list[]": [domain], "page": 1, "per_page": per_page}, send=send)
        self.last_raw_keys = sorted(data)
        people = data.get("people") or []
        self.last_total = data.get("total_entries", (data.get("pagination") or {}).get("total_entries", len(people)))
        return people

    def match(self, person_id: str) -> dict:
        """1 credit: one person's full name, current title, LinkedIn URL, work email and its status, employer.
        Personal emails and phone numbers are never requested."""
        data = self._call("POST", "people/match", {"id": person_id, "reveal_personal_emails": "false",
                                                   "reveal_phone_number": "false"}, MATCH_CREDITS)
        return data.get("person") or {}
