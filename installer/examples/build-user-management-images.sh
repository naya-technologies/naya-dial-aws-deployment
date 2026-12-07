#!/usr/bin/env bash
set -euo pipefail

workspace="${WORKSPACE_ROOT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
tag="${IMAGE_TAG:-core-user-management-dev-20261124-1}"
registry="${IMAGE_REGISTRY:-807256497891.dkr.ecr.us-east-1.amazonaws.com/aidial}"
core_gradle="${CORE_GRADLE_BIN:-gradle}"
admin_gradle="${ADMIN_GRADLE_BIN:-gradle}"

# Test first. The prebuilt Dockerfiles copy only the resulting production artifacts;
# dependencies and build tools are never copied from the host into runtime images.
(
  cd "$workspace/ai-dial-core"
  "$core_gradle" :server:installDist :server:test --tests '*UserApiTest' --tests '*UserEnforcementApiTest' \
    --tests '*UserInputTest' --tests '*CognitoUserIdentityProviderTest' --tests '*PostgresUserStoreTest' :server:checkstyleMain
)
(
  cd "$workspace/ai-dial-admin-backend"
  "$admin_gradle" :bootJar :test --tests '*UserControllerTest' --tests '*UserImportParserTest' \
    --tests '*UserAdmissionFilterTest' :checkstyleMain
)
(
  cd "$workspace/naya-dial-ui"
  npm ci --ignore-scripts
  npm run build
  npm exec vitest run server/lib/userAccess.test.ts
)
(
  cd "$workspace/naya-dial-ai-admin-frontend"
  NEXT_TELEMETRY_DISABLED=1 NX_DAEMON=false npm run build
)

repos=(ai-dial-core ai-dial-admin-backend naya-dial-ui naya-dial-ai-admin-frontend)
images=(aidial-core ai-dial-admin-backend naya-dial-ui aidial-admin-frontend)
for index in "${!repos[@]}"; do
  repo="${repos[$index]}"
  image="$registry/${images[$index]}:$tag"
  docker build --platform linux/amd64 -f "$workspace/$repo/Dockerfile.prebuilt" -t "$image" "$workspace/$repo"
  docker image inspect "$image" --format '{{.RepoTags}} {{.Id}} {{.Os}}/{{.Architecture}}'
done

echo 'All four images are local. This script does not push images or deploy the environment.'
