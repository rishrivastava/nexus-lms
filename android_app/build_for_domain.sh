#!/usr/bin/env bash
set -euo pipefail

if [ $# -lt 1 ]; then
  echo "Usage: ./build_for_domain.sh https://your-permanent-lms-domain.com"
  exit 1
fi

NEW_URL="${1%/}"
if [[ ! "$NEW_URL" =~ ^https:// ]]; then
  echo "Error: Google Play Store production URLs must use https://"
  exit 1
fi

cd "$(dirname "$0")"

python3 - "$NEW_URL" <<'PY'
import re, sys
url = sys.argv[1]
path = "app/build.gradle.kts"
text = open(path).read()
updated = re.sub(
    r'buildConfigField\(\s*"String",\s*"LMS_BASE_URL",\s*".*?"\s*\)',
    f'buildConfigField(\n      "String",\n      "LMS_BASE_URL",\n      "\\"{url}\\""\n    )',
    text,
    flags=re.DOTALL
)
open(path, "w").write(updated)
print(f"Updated LMS_BASE_URL to {url}")
PY

export JAVA_HOME="${JAVA_HOME:-$HOME/.jdks/jdk-17/Contents/Home}"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"

./gradlew assembleRelease bundleRelease --no-daemon

mkdir -p release
cp -f app/build/outputs/apk/release/app-release.apk release/NexusLMS-release.apk
cp -f app/build/outputs/bundle/release/app-release.aab release/NexusLMS-release.aab
echo "Done! Outputs ready in $(pwd)/release/"
