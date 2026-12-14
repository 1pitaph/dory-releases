#!/usr/bin/env bash
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }

repo=1pitaph/dory-releases
tag_pattern='^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'
stage=${1:?pass the staged release directory}
branch=${2:?pass the publishing branch name}
tag=${branch#publish/}
version=${tag#v}
[[ ${GITHUB_REPOSITORY:-} == "$repo" ]] || fail 'Run this publisher in the public Dory releases repository.'
[[ $branch == "publish/$tag" && $tag =~ $tag_pattern ]] || fail 'Expected a publish/vX.Y.Z branch.'
[[ -n ${DORY_UPDATE_PUBLIC_KEY:-} ]] || fail 'DORY_UPDATE_PUBLIC_KEY is required.'

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
download() {
  curl --silent --show-error --fail --location --proto '=https' --proto-redir '=https' \
    --connect-timeout 10 --max-time 90 --output "$2" "$1"
}

releases=$(gh release list --repo "$repo" --limit 100 --json tagName,isDraft,isPrerelease,isLatest)
current=$(jq -r --arg tag "$tag" '.[] | select(.tagName == $tag) | .isDraft' <<< "$releases")
[[ -z $current || $current == true ]] || fail 'This version is already public.'
latest=$(jq -r '.[] | select(.isLatest and (.isDraft or .isPrerelease | not)) | .tagName' <<< "$releases")
base="https://github.com/$repo/releases"
if [[ -n $latest ]]; then
  [[ $latest =~ $tag_pattern ]] || fail 'The latest stable release has an unexpected version.'
  download "$base/download/$latest/appcast.xml" "$work/previous.xml"
elif [[ $(jq '[.[] | select((.isDraft or .isPrerelease) | not)] | length' <<< "$releases") != 0 ]]; then
  fail 'Could not determine the previous stable release.'
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
python3 "$script_dir/validate-release.py" "$stage" "$base/download/$tag" "$version" \
  "${latest#v}" "$work/previous.xml" "$work/notes.md" > "$work/manifest"
names=()
{
  IFS= read -r source_commit
  while IFS= read -r name; do
    names+=("$name")
  done
} < "$work/manifest"
marker="Source commit: $source_commit"

if [[ $current == true ]]; then
  draft=$(gh release view "$tag" --repo "$repo" --json body,databaseId,isDraft,isPrerelease)
  jq -e --arg marker "$marker" '.isDraft and (.isPrerelease | not) and (.body | gsub("\r"; "") | split("\n") | any(. == $marker))' <<< "$draft" >/dev/null \
    || fail 'The existing draft belongs to a different source commit.'
  gh release edit "$tag" --repo "$repo" --notes-file "$work/notes.md"
else
  gh release create "$tag" --repo "$repo" --target main --title "Dory $version" --notes-file "$work/notes.md" --draft
fi
draft=$(gh release view "$tag" --repo "$repo" --json body,databaseId,isDraft,isPrerelease)
jq -e '.isDraft and (.isPrerelease | not)' <<< "$draft" >/dev/null || fail 'Expected a stable release draft.'
[[ $(jq -r .body <<< "$draft" | tr -d '\r') == "$(cat "$work/notes.md")" ]] \
  || fail 'GitHub draft notes do not match the signed release notes.'
release_id=$(jq -er '.databaseId | numbers' <<< "$draft")

read_assets() {
  gh api "repos/$repo/releases/$release_id/assets" --paginate --slurp | jq -c 'add // []'
}

asset_matches() {
  local name=$1 asset=$2 digest expected
  [[ $(jq -r '.state' <<< "$asset") == uploaded ]] || return 1
  [[ $(jq -r '.size' <<< "$asset") == "$(wc -c < "$stage/$name" | tr -d '[:space:]')" ]] || return 1
  digest=$(jq -r '.digest // empty' <<< "$asset")
  if [[ -n $digest ]]; then
    expected=$(shasum -a 256 "$stage/$name")
    [[ $digest == "sha256:${expected%% *}" ]]
  else
    mkdir -p "$work/downloaded"
    gh release download "$tag" --repo "$repo" --dir "$work/downloaded" --pattern "$name" --clobber \
      && cmp -s "$stage/$name" "$work/downloaded/$name"
  fi
}

expected_names=$(printf '%s\n' "${names[@]}" | jq -R . | jq -cs 'sort')
assets=$(read_assets)
jq -e --argjson expected "$expected_names" 'all(.[].name; . as $name | $expected | index($name) != null)' <<< "$assets" >/dev/null \
  || fail 'The release draft contains an unexpected asset.'

for name in "${names[@]}"; do
  asset=$(jq -c --arg name "$name" '.[] | select(.name == $name)' <<< "$assets")
  if [[ -z $asset ]] || ! asset_matches "$name" "$asset"; then
    gh release upload "$tag" --repo "$repo" --clobber "$stage/$name"
  fi
done

assets=$(read_assets)
[[ $(jq -c '[.[].name] | sort' <<< "$assets") == "$expected_names" ]] || fail 'The uploaded release asset set is incomplete.'
for name in "${names[@]}"; do
  asset=$(jq -c --arg name "$name" '.[] | select(.name == $name)' <<< "$assets")
  asset_matches "$name" "$asset" || fail "GitHub did not store the expected $name bytes."
done

gh release edit "$tag" --repo "$repo" --draft=false --latest
installer="Dory-$version.dmg"
for attempt in {1..6}; do
  if download "$base/latest/download/appcast.xml?dory=$tag-$attempt" "$work/public.xml" \
    && cmp -s "$stage/appcast.xml" "$work/public.xml" \
    && download "$base/download/$tag/$installer" "$work/public.dmg" \
    && cmp -s "$stage/$installer" "$work/public.dmg"; then
    printf 'Published Dory %s and verified the public DMG and appcast.\n' "$version"
    exit 0
  fi
  [[ $attempt == 6 ]] || sleep 5
done
fail 'The release is public but its DMG or appcast could not be verified.'
