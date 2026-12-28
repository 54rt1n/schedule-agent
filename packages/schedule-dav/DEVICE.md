# Read-only device verification

The server listens on a Unix socket. Use a trusted HTTPS proxy for device
access and keep the account read-only. Disposable write tests require direct
TLS and must not run through the proxy. Use a separate test profile and account;
agree on the network route, certificate owner, test window and teardown first.

1. **Resolve reachability and trust first.** Agree on a private hostname and
   route, firewall scope and DNS. Separately qualify the TLS endpoint and every
   proxy hop with disposable data before phone use. For local TLS termination,
   follow the restricted socket requirements in README.md. Preserve the full
   configured mount (for example `/schedule/dav/`), DAV methods,
   Depth, Authorization and XML. Verify the phone trusts the full certificate
   chain and hostname; never bypass TLS checks. The socket-pair test certificate
   is not a deployment certificate. Disable credential/body logging throughout.
2. **Confirm identity.** Pin one disposable CLI data directory, database ID,
   timezone and calendar. Use a dedicated revocable token, not Hermes credentials.
   Verify the intended installed CLI/MCP profile independently before claiming
   installed integration. Seed an ordinary event, a date-only event, a point,
   a DST-crossing old weekly series with a skip and moved instances inside and
   outside the cutoff, plus a separate hidden calendar. Check CLI results first.
3. **Discover.** Record Android, F-Droid DAVx⁵ and calendar app versions. Use
   the approved HTTPS base URL including the mount, the configured `SCHEDULE_DAV_USERNAME` and the test
   token. Enable only the selected read-only calendar. Verify no tasks, other
   calendars or unrelated accounts appear or change. Confirm OPTIONS/PROPFIND
   and query/multiget behavior from redacted status and method evidence.
4. **Compare.** Sync twice unchanged. Check titles, wall times, exclusive dates,
   original vs moved instances, no duplicates and no writable permission. Enable
   the past-event cutoff. Confirm the old master still contributes future events.
   Apply server-side create/edit/delete via isolated CLI/MCP and manually sync
   after each. Then make a new server-only edit, **do not manually sync**, and
   wait for an automatic cycle. Record before/after CTag, cycle timing, results
   and any battery/background restrictions. A manual retry is not a background pass.
5. **Stop and recover.** On incomplete listings, misplaced data, errors or any
   write capability, disable sync first. Revoke the credential, stop the test
   endpoint and remove the private route and disposable account. Keep only redacted results.
