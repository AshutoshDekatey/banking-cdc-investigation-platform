#!/usr/bin/env bash
# Source from the isolated M5 runner; never changes Docker's image-store settings.
# These functions are intentionally separate so the transport can be regression-tested.
m5_cri_ref() {
    local image=$1 first
    if [[ "$image" != */* ]]; then printf "docker.io/library/%s" "$image"; return; fi
    first=${image%%/*}
    if [[ "$first" == *.* || "$first" == *:* || "$first" == localhost ]]; then printf "%s" "$image";
    else printf "docker.io/%s" "$image"; fi
}
m5_load_image() {
    local cluster=$1 node=$2 platform=$3 image=$4 archive=$5 origin=$6
    local imported=0 ref
    ref=$(m5_cri_ref "$image")
    echo "M5_IMAGE_LOADING=$image platform=$platform"
    rm -f -- "$archive"
    # Modern Docker Desktop's containerd store can export an index referring to
    # platforms it has not downloaded. Export just the actual kind node platform.
    if docker image save --help | grep -q -- '--platform'; then
        if docker image save --platform "$platform" --output "$archive" "$image" &&
           kind load image-archive "$archive" --name "$cluster"; then
            imported=1
        fi
    else
        # Older Docker engines with the classic image store lack --platform.
        # The application images are built for the node's architecture.
        if docker image save --output "$archive" "$image" &&
           kind load image-archive "$archive" --name "$cluster"; then
            imported=1
        fi
    fi
    rm -f -- "$archive"

    # Confirm that the required tag is visible through the node's CRI, not
    # merely that kind returned zero. Public registry images have an additional
    # fallback: pull directly on the isolated node, bypassing host archives.
    if ((imported == 1)) && docker exec "$node" crictl inspecti "$ref" >/dev/null; then
        echo "M5_IMAGE_READY=$image via=archive"
        return 0
    fi
    if [[ "$origin" == registry ]]; then
        echo "M5_IMAGE_FALLBACK=$image via=node-registry-pull" >&2
        if docker exec "$node" crictl pull "$ref" &&
           docker exec "$node" crictl inspecti "$ref" >/dev/null; then
            echo "M5_IMAGE_READY=$image via=node-registry-pull"
            return 0
        fi
    fi
    echo "M5_IMAGE_ARCHIVE_FAILED=$image platform=$platform" >&2
    return 1
}


# Last-resort local-image path: export a fresh single-platform Docker archive
# directly from Buildx, bypassing the host containerd image store entirely.
m5_load_direct_build() {
    local cluster=$1 node=$2 platform=$3 image=$4 archive=$5 ref
    shift 5
    ref=$(m5_cri_ref "$image")
    echo "M5_IMAGE_FALLBACK=$image via=direct-build-archive" >&2
    rm -f -- "$archive"
    if docker buildx build --platform "$platform" --provenance=false --sbom=false \
         --output "type=docker,dest=$archive" -t "$image" "$@" . &&
       kind load image-archive "$archive" --name "$cluster" &&
       docker exec "$node" crictl inspecti "$ref" >/dev/null; then
        rm -f -- "$archive"
        echo "M5_IMAGE_READY=$image via=direct-build-archive"
        return 0
    fi
    rm -f -- "$archive"
    echo "M5_IMAGE_FAILED=$image platform=$platform" >&2
    return 1
}
