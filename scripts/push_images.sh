#!/usr/bin/env bash
# Build the broker and worker images and push them to ECR, tagged with the current
# commit SHA. A tag must mean exactly one build of exactly one commit, because the
# incident agent uses it to work out which code is running and what to roll back to.
#
# CI normally does this (.github/workflows/ci.yml), and only after the tests pass. This
# script skips the tests: it is the manual override, e.g. to ship a planted bug in a drill.
#
# Usage: ./scripts/push_images.sh
set -euo pipefail

export AWS_PROFILE="${AWS_PROFILE:-aegis-admin}"
REGION="${AWS_REGION:-us-east-1}"

# Work from the repo root so the build context is right wherever this is run from.
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"

# The Dockerfile copies the folder as it is on disk, so uncommitted or untracked
# files would end up in an image labelled with a commit that doesn't contain them.
if [ -n "$(git status --porcelain)" ]; then
  echo "Refusing to build: commit or stash these changes first." >&2
  git status --short >&2
  exit 1
fi

# The agent asks GitHub for the diff of the deployed SHA, so GitHub must have it.
# Fetch first: the check below only knows what this clone last saw of the remote.
git fetch --quiet --prune
if [ -z "$(git branch -r --contains HEAD)" ]; then
  echo "Refusing to build: $(git rev-parse --short HEAD) isn't on GitHub yet. Run git push first." >&2
  exit 1
fi

TAG="$(git rev-parse --short HEAD)"
ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
REGISTRY="${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com"

aws ecr get-login-password --region "$REGION" |
  docker login --username AWS --password-stdin "$REGISTRY"

for app in broker worker; do
  # Never overwrite a tag. This also makes a re-run after a partial failure safe:
  # whatever already made it to ECR is skipped and only the rest gets built.
  if aws ecr describe-images --region "$REGION" --repository-name "$app" \
    --image-ids imageTag="$TAG" >/dev/null 2>&1; then
    echo "${app}:${TAG} is already in ECR, skipping."
    continue
  fi

  docker buildx build --platform linux/amd64 --build-arg APP_NAME="$app" \
    -t "${REGISTRY}/${app}:${TAG}" --push .
done

echo "Done. Image tag: ${TAG}"
