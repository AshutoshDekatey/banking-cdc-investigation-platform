"""Test the precise M5 image transport commands without a Docker daemon."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Mock the Docker and kind commands but run the actual Bash helper.
MOCK = r'''
set -euo pipefail
source scripts/m5_images.sh
docker() {
    echo "docker $*" >> "$TRACE"
    if [[ "$1 $2 $3" == "image save --help" ]]; then
        [[ "$SCENARIO" == legacy ]] && echo "Usage: save" || echo "Options: --platform"
        return 0
    fi
    if [[ "$1 $2" == "image save" ]]; then
        [[ "$SCENARIO" == save-fail ]] && return 1
        return 0
    fi
    if [[ "$1 $2" == "buildx build" ]]; then
        [[ "$SCENARIO" != direct-fail ]]
        return
    fi
    if [[ "$1" == exec && "$3 $4" == "crictl inspecti" ]]; then
        [[ "$SCENARIO" != missing-tag ]]
        return
    fi
    if [[ "$1" == exec && "$3 $4" == "crictl pull" ]]; then
        return 0
    fi
    return 99
}
kind() {
    echo "kind $*" >> "$TRACE"
    [[ "$SCENARIO" != import-fail ]]
}
m5_load_image test-cluster test-node linux/amd64 "$IMAGE" "$ARCHIVE" "$ORIGIN"
'''

class ImageTransportTests(unittest.TestCase):
    def run_scenario(self, scenario="success", image="postgres:16.9", origin="registry", direct=False):
        with tempfile.TemporaryDirectory() as temp:
            trace = Path(temp) / "trace"
            archive = Path(temp) / "image.tar"
            args = MOCK
            if direct:
                args = args[:args.rindex("m5_load_image")] + (
                    'm5_load_direct_build test-cluster test-node linux/amd64 "$IMAGE" "$ARCHIVE" '
                    '-f investigation/Dockerfile --build-arg BANKING_RELEASE=m5-r2\n'
                )
            p = subprocess.run(
                ["bash", "-c", args], cwd=ROOT, text=True, capture_output=True,
                env=dict(os.environ, TRACE=str(trace), ARCHIVE=str(archive),
                         SCENARIO=scenario, IMAGE=image, ORIGIN=origin),
            )
            return p, trace.read_text(), str(archive)

    def test_platform_archive_and_cri_tag(self):
        p, trace, archive = self.run_scenario()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"docker image save --platform linux/amd64 --output {archive} postgres:16.9", trace)
        self.assertIn(f"kind load image-archive {archive} --name test-cluster", trace)
        self.assertIn("docker exec test-node crictl inspecti docker.io/library/postgres:16.9", trace)
        self.assertIn("M5_IMAGE_READY=postgres:16.9 via=archive", p.stdout)

    def test_public_import_failure_falls_back_to_node_pull(self):
        p, trace, _ = self.run_scenario("import-fail", "quay.io/debezium/connect:3.1.2.Final")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("crictl pull quay.io/debezium/connect:3.1.2.Final", trace)
        self.assertIn("via=node-registry-pull", p.stdout)

    def test_local_image_never_pulled_from_registry(self):
        p, trace, _ = self.run_scenario("import-fail", "banking-m5-investigation:test-r1", "local")
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("crictl pull", trace)
        self.assertNotIn("M5_IMAGE_READY", p.stdout)

    def test_successful_import_without_cri_tag_is_not_pass(self):
        p, _, _ = self.run_scenario("missing-tag", "banking-m5-core:test", "local")
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("M5_IMAGE_READY", p.stdout)

    def test_classic_docker_save(self):
        p, trace, archive = self.run_scenario("legacy")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"docker image save --output {archive} postgres:16.9", trace)

    def test_direct_build_archive_with_release_args(self):
        p, trace, archive = self.run_scenario(image="banking-m5-investigation:test-r2", origin="local", direct=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"--output type=docker,dest={archive} -t banking-m5-investigation:test-r2", trace)
        self.assertIn("--provenance=false --sbom=false", trace)
        self.assertIn("-f investigation/Dockerfile --build-arg BANKING_RELEASE=m5-r2 .", trace)
        self.assertIn("via=direct-build-archive", p.stdout)

    def test_direct_build_failure_does_not_emit_ready(self):
        p, _, _ = self.run_scenario("direct-fail", "banking-m5-investigation:test-r2", "local", True)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("M5_IMAGE_READY", p.stdout)

if __name__ == "__main__":
    unittest.main()
