"""The only place in this repository where a boto3 client is constructed.

Two rules live here, and both are enforced rather than documented.

**No ``endpoint_url`` argument, anywhere.** Endpoint selection is the SDK's job, driven by
the ``AWS_ENDPOINT_URL_<SERVICE>`` variables the stage-selected endpoint profile exports
before any client is built (``deploy/config.py``). A keyword argument would pin one plane
of one deployment to one host, and it is the single easiest way to make a published
reference implementation unusable outside the account it was written in.

**A dry run constructs no client at all.** ``--dry-run`` sets the module flag below, and
every client request while it is set raises :class:`DryRunViolation`. That is what turns
"we remembered not to call AWS" into an enforced property rather than a convention: the
guard is what fails, not a reviewer who checked. The flag lives at
module scope deliberately — a caller-threaded flag can be forgotten in one branch, and the
one branch that forgets it is the one that spends money.
"""

from __future__ import annotations

import threading


class DryRunViolation(RuntimeError):
    """A client was requested on a path that promised to make no AWS call."""


_LOCK = threading.Lock()
_DRY_RUN = False
_CLIENTS: dict = {}


def set_dry_run(enabled: bool) -> None:
    """Switch the no-client guard on or off. Called once, by the CLI, before any work."""
    global _DRY_RUN
    with _LOCK:
        _DRY_RUN = bool(enabled)


def dry_run() -> bool:
    return _DRY_RUN


def reset() -> None:
    """Drop the client cache and the guard. For tests, and for nothing else."""
    global _DRY_RUN
    with _LOCK:
        _DRY_RUN = False
        _CLIENTS.clear()


def client(service: str, region: str, config=None):
    """A boto3 client for ``service`` in ``region``, cached per (service, region, config).

    Credentials come from the default chain: there is no profile argument, because a
    reference implementation that takes one teaches readers to commit a profile name.

    ``config`` is an optional ``botocore.config.Config``. The defaults are right for the
    control plane, whose calls are short and idempotent, and wrong for an agent invoke:
    botocore's ``read_timeout`` is 60s and its legacy retry mode makes five attempts, so a
    turn that goes quiet for a minute is **re-invoked** up to five times and then reported
    as a client failure. An agent turn is not idempotent, so the caller that invokes one
    passes its own config rather than inheriting these (``e2e/drive/activity.py``).
    """
    if _DRY_RUN:
        raise DryRunViolation(
            f"a {service} client was requested while --dry-run is set. A dry run prints "
            "the plan and makes no AWS call, so this is a bug in the calling path: the "
            "call it was about to make belongs behind the plan/apply split."
        )
    key = (service, region, _config_key(config))
    with _LOCK:
        if key not in _CLIENTS:
            import boto3

            _CLIENTS[key] = boto3.client(service, region_name=region, config=config)
        return _CLIENTS[key]


def _config_key(config):
    """A hashable fingerprint of the settings that make two clients different."""
    if config is None:
        return None
    return (config.connect_timeout, config.read_timeout, repr(config.retries))


def credentials():
    """The default chain's credentials, for the one request this repository signs by hand.

    A Gateway target is confirmed with a signed ``POST {gatewayUrl}/{targetName}/invocations``
    — there is no SDK operation for it, because a runtime target is addressed by path — so
    that one call needs the credentials rather than a client. They come from the same
    default chain every client uses, and this stays in this module so ``boto3`` is imported
    in exactly one place. The dry-run guard applies for the same reason it applies to a
    client: a dry run resolves nothing and calls nothing.
    """
    if _DRY_RUN:
        raise DryRunViolation(
            "credentials were requested while --dry-run is set. A dry run prints the plan "
            "and signs nothing, so the call this was about to sign belongs behind the "
            "plan/apply split."
        )
    import boto3

    return boto3.Session().get_credentials()


def resolved_endpoint(service_client) -> str:
    """The host a client resolved, for the preflight banner.

    Read off the client rather than computed, so what is printed is what will be called.
    """
    return getattr(getattr(service_client, "meta", None), "endpoint_url", "") or ""
