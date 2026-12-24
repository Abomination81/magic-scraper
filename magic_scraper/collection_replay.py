"""Expired profiles can identify saved artifacts without acquiring network capability."""

import copy
import time
from urllib.parse import urlsplit

from .access import AccessController
from .sessions import ProfileLease

EXPIRED = "Access profile expired; prepare it again"


class ReplayTransport:
    """Metadata and reporting only: no HTTP client, browser or credential export."""

    local_only = True

    def __init__(self, policy, profile):
        self.policy, self.profile = policy, profile
        self.native = None
        self.access = AccessController(copy.deepcopy(profile.data.get("access", {})))
        self.requests = self.bytes = 0
        self.closed = False
        self.hosts = {urlsplit(u).netloc for u in [policy.url, *policy.seed_urls]} | set(policy.allowed_hosts)

    def stats(self):
        metadata = self.profile.metadata()
        metadata.update(http_access_verified=False, verification_scope="saved_profile_metadata_only")
        return {
            **({"native_access": self.native.report()} if self.native else {}),
            "requests": 0,
            "response_bytes": 0,
            "allowed_hosts": sorted(self.hosts),
            "engines": ["verified_checkpoint"],
            "access": self.access.report(),
            "access_profile": metadata,
        }

    async def close(self):
        if not self.closed:
            self.closed = True
            self.profile.close()


def profile_transport(policy, transport_type, client=None):
    if not policy.access_profile:
        return transport_type(policy, client=client)
    lease = ProfileLease(policy.access_profile, policy.profiles_dir, allow_expired=True)
    try:
        if lease.data["expires_at"] <= time.time():
            return ReplayTransport(policy, lease)
        transport = transport_type(policy, client=client, profile=lease)
        transport.owns_profile = True
        return transport
    except BaseException:
        lease.close()
        raise


collection_transport = profile_transport
