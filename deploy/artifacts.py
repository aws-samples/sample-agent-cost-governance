"""Build inputs: four Lambda zips — three tools and the evaluator — and the agent image.

Both are content-addressed, and for the same reason: a deploy that rebuilds and re-uploads
unchanged bytes produces a new object version, a new image and a new runtime version, and
then nothing in the account tells you whether anything actually changed. So the object key
and the image tag both carry a hash of the content that went into them, and a build whose
hash is unchanged is skipped and said to be skipped.

The image is built for ``linux/arm64`` — the architecture AgentCore Runtime requires — and
each runtime is created from the resolved **digest**, never from a tag: an immutable
repository plus a digest is what makes "which image is this fleet running" answerable.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path

from deploy.config import EVALUATOR_LAMBDA_NAME, TOOL_NAMES

REPO_ROOT = Path(__file__).resolve().parent.parent

# What goes into one tool's zip: its own handler plus the shared EDGAR helpers, which is
# what the handlers import. Nothing else — a zip that carries the test suite is a zip whose
# cold start pays for the test suite.
TOOLS_DIR = REPO_ROOT / "tools"
SHARED_DIR = TOOLS_DIR / "shared"

AGENT_DIR = REPO_ROOT / "agents"

# Every file whose content decides whether the image must be rebuilt. The lock file is in
# the set deliberately: a dependency upgrade with no source change still produces a
# different image, and leaving the lock out would silently reuse the old one.
IMAGE_CONTENT_GLOBS = ("Dockerfile", "pyproject.toml", "uv.lock", "**/*.py")

IMAGE_PLATFORM = "linux/arm64"

# Preferred first. Both support `buildx`-style multi-platform builds.
BUILDERS = ("finch", "docker")


class ArtifactError(RuntimeError):
    """A build input is missing, or a builder failed."""


@dataclass(frozen=True)
class Artifact:
    """One built input, named by what it is and what went into it."""

    name: str
    key: str
    content_hash: str
    size_bytes: int = 0


# --------------------------------------------------------------------------------------
# Lambda zips
# --------------------------------------------------------------------------------------


def tool_module_dir(tool: str) -> Path:
    """``edgar-facts`` -> ``tools/edgar_facts``. Names take dashes, packages underscores."""
    return TOOLS_DIR / tool.replace("-", "_")


def zip_bytes(tool: str, *, include_shared: bool = True) -> bytes:
    """One function's deployment zip, built in memory and byte-stable.

    Byte stability matters: the key carries the content hash, so two builds of identical
    sources must produce identical bytes. That is why every entry is written with a fixed
    timestamp rather than the file's mtime.

    ``include_shared=False`` packages the handler alone, which is what the cost-efficiency
    evaluator needs: it imports nothing from this repository, so the shared EDGAR helpers
    would be dead weight in its zip. It is a keyword with a default rather than a second
    function so the three tool zips keep their exact bytes — folding the shared directory
    into their archives differently would re-key all three and force three function updates
    that change no behaviour.
    """
    module_dir = tool_module_dir(tool)
    handler = module_dir / "handler.py"
    if not handler.is_file():
        raise ArtifactError(f"{handler} does not exist, so {tool} cannot be packaged.")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        _write_entry(archive, "handler.py", handler)
        if include_shared:
            for path in sorted(SHARED_DIR.glob("*.py")):
                _write_entry(archive, f"shared/{path.name}", path)
    return buffer.getvalue()


def _write_entry(archive: zipfile.ZipFile, name: str, path: Path) -> None:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    archive.writestr(info, path.read_bytes())


def object_key(tool: str, content_hash: str) -> str:
    """``lambda/<tool>/<hash>.zip`` — content-addressed, so a re-upload is a no-op."""
    return f"lambda/{tool}/{content_hash}.zip"


def content_hash(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()[:16]


def build_tool_artifacts() -> dict:
    """Build all three zips in memory and return ``{tool: (Artifact, bytes)}``."""
    built = {}
    for tool in TOOL_NAMES:
        payload = zip_bytes(tool)
        digest = content_hash(payload)
        built[tool] = (Artifact(tool, object_key(tool, digest), digest, len(payload)),
                       payload)
    return built


def build_evaluator_artifact() -> dict:
    """The evaluator's zip, in the same ``{name: (Artifact, bytes)}`` shape as the tools'.

    One file in it. The handler is a pure function of its event — no boto3, no network, no
    import from this repository — so there is nothing else to carry, and the same shape
    means ``upload_tool_artifacts`` uploads it without a second code path.
    """
    payload = zip_bytes(EVALUATOR_LAMBDA_NAME, include_shared=False)
    digest = content_hash(payload)
    return {EVALUATOR_LAMBDA_NAME: (
        Artifact(EVALUATOR_LAMBDA_NAME, object_key(EVALUATOR_LAMBDA_NAME, digest), digest,
                 len(payload)),
        payload)}


def build_lambda_artifacts() -> dict:
    """Every Lambda zip one ``apply`` uploads: the three tools and the evaluator."""
    return {**build_tool_artifacts(), **build_evaluator_artifact()}


def upload_tool_artifacts(s3, bucket: str, built: dict, printer=print) -> dict:
    """Upload each zip unless an object already exists at its content-addressed key."""
    from botocore.exceptions import ClientError

    keys = {}
    for tool, (artifact, payload) in sorted(built.items()):
        try:
            s3.head_object(Bucket=bucket, Key=artifact.key)
            printer(f"  [skip  ] {tool:<14} {artifact.key} is already uploaded")
        except ClientError:
            s3.put_object(Bucket=bucket, Key=artifact.key, Body=payload)
            printer(f"  [upload] {tool:<14} {artifact.key} ({artifact.size_bytes} bytes)")
        keys[tool] = artifact.key
    return keys


# --------------------------------------------------------------------------------------
# The agent image
# --------------------------------------------------------------------------------------


def image_content_files(agent_dir=None) -> list:
    """Every file whose content decides the image tag, sorted for a stable hash."""
    root = Path(agent_dir or AGENT_DIR)
    found = set()
    for pattern in IMAGE_CONTENT_GLOBS:
        for path in root.glob(pattern):
            if path.is_file() and "__pycache__" not in path.parts:
                found.add(path)
    return sorted(found)


def image_content_hash(agent_dir=None) -> str:
    """A hash over the image's sources, including the lock file."""
    root = Path(agent_dir or AGENT_DIR)
    digest = hashlib.sha256()
    for path in image_content_files(root):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def image_tag(content: str) -> str:
    return f"agent-{content}"


def find_builder(candidates=BUILDERS):
    """The first available container builder, or an ArtifactError naming both."""
    for builder in candidates:
        if shutil.which(builder):
            return builder
    raise ArtifactError(
        "no container builder found. The agent image is built for " + IMAGE_PLATFORM +
        ", so one of " + " or ".join(candidates) + " must be installed and able to build "
        "for that platform."
    )


def build_command(builder: str, repository_uri: str, tag: str, agent_dir=None) -> list:
    """The exact build command, returned rather than run, so a plan can print it."""
    root = Path(agent_dir or AGENT_DIR)
    return [
        builder, "build", "--platform", IMAGE_PLATFORM,
        "-t", f"{repository_uri}:{tag}", "-f", str(root / "Dockerfile"), str(root),
    ]


def build_and_push(repository_uri: str, tag: str, *, builder=None, agent_dir=None,
                   runner=subprocess.run, printer=print) -> str:
    """Build for linux/arm64 and push. Returns the pushed tag."""
    builder = builder or find_builder()
    for command in (build_command(builder, repository_uri, tag, agent_dir),
                    [builder, "push", f"{repository_uri}:{tag}"]):
        printer("  $ " + " ".join(command))
        result = runner(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise ArtifactError(
                f"`{' '.join(command)}` failed with exit {result.returncode}:\n"
                f"{(result.stderr or result.stdout or '').strip()}"
            )
    return tag


def resolve_digest(ecr, repository: str, tag: str) -> str:
    """The image's immutable digest, which is what every runtime is created from."""
    described = ecr.describe_images(repositoryName=repository,
                                    imageIds=[{"imageTag": tag}])
    details = described.get("imageDetails") or []
    if not details:
        raise ArtifactError(
            f"no image is tagged {tag!r} in repository {repository!r}, so no digest can be "
            "pinned. A runtime created from a tag can silently change under the fleet, "
            "which is why the tag alone is not accepted here."
        )
    return details[0]["imageDigest"]


def image_uri(repository_uri: str, digest: str) -> str:
    return f"{repository_uri}@{digest}"


def ensure_image(ecr, repository: str, repository_uri: str, *, recorded_hash: str = "",
                 agent_dir=None, runner=subprocess.run, printer=print) -> dict:
    """Build the image unless its content hash is unchanged, then pin the digest."""
    content = image_content_hash(agent_dir)
    tag = image_tag(content)
    if recorded_hash == content:
        printer(f"  [skip  ] agent image content hash {content} is unchanged")
    else:
        build_and_push(repository_uri, tag, agent_dir=agent_dir, runner=runner,
                       printer=printer)
    digest = resolve_digest(ecr, repository, tag)
    return {"content_hash": content, "image_tag": tag, "image_digest": digest,
            "image_uri_digest": image_uri(repository_uri, digest)}


# --------------------------------------------------------------------------------------
# Plan
# --------------------------------------------------------------------------------------


def plan(names) -> list:
    """Every artifact call ``apply`` would make. Builds no client and runs no builder."""
    lines = []
    for tool, (artifact, _payload) in sorted(build_lambda_artifacts().items()):
        lines.append(("s3:PutObject",
                      f"s3://{names.bucket}/{artifact.key} ({artifact.size_bytes} bytes, "
                      "skipped when the key already exists)"))
    content = image_content_hash()
    lines.append((f"{BUILDERS[0]} build",
                  f"{IMAGE_PLATFORM} -> {names.ecr_repository}:{image_tag(content)} "
                  f"(content hash {content}, skipped when unchanged)"))
    lines.append(("ecr:DescribeImages",
                  f"resolve the digest of {names.ecr_repository}:{image_tag(content)}; "
                  "every runtime is created from the digest, never the tag"))
    return lines
