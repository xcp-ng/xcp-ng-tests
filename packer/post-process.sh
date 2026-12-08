#!/bin/sh
# Packer post-processor: checks the XVA the build exported, then gives it the
# name it is published under. alpine-uefi.pkr.hcl sets:
#   XVA           the exported XVA, named after the VM
#   IMAGE         the name to give it
#   HOST_VERSION  the XCP-ng version it must come from, such as 8.1
set -eu

repo=$(dirname "$0")/..

fail() {
    echo "$*" >&2
    exit 1
}

# An imported VM joins the network with the same name, or else the one with
# the same bridge: xenbr0 on the CI hosts.
out=$(uv run --project "$repo" python "$repo/scripts/xva_bridge.py" "$XVA" 2>&1) || fail "$out"
bridge=$(echo "$out" | sed -n 's/.*Found bridge //p')
echo "XVA bridge: $bridge"
[ "$bridge" = xenbr0 ] || fail "The XVA uses bridge '$bridge', not xenbr0: build on a network that uses it"

# An XVA imports only on XCP-ng versions at least as recent as the one that
# exported it, which its ova.xml records.
version=$(tar -xOf "$XVA" ova.xml | grep -o '<name>product_version</name><value>[^<]*' | sed 's/.*>//')
echo "XVA exported from XCP-ng $version"
case "$version" in
    "$HOST_VERSION".*) ;;
    *) fail "The XVA comes from XCP-ng '$version', not $HOST_VERSION: build on an XCP-ng $HOST_VERSION host" ;;
esac

# -force empties the output directory before the build.
[ ! -e "$IMAGE" ] || fail "$IMAGE already exists: move it away, or build with -force"
mv "$XVA" "$IMAGE"
