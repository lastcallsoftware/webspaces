"""Exercise deploy.sh with mocked server commands; never deploy or contact ACME."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "deploy.sh"
DOMAINS = {
    "lastcallsoftware.com",
    "www.lastcallsoftware.com",
    "pwholmes.lastcallsoftware.com",
    "trackeats.lastcallsoftware.com",
    "aisandbox.lastcallsoftware.com",
}

# All commands that could change the host or contact production are intercepted.
# Certificate hostname checks still use real OpenSSL against temporary fixtures.
COMMAND_STUB = r'''#!/usr/bin/python3
import json
import os
from pathlib import Path
import subprocess
import sys

name = Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["COMMAND_LOG"], "a") as log:
    log.write(json.dumps([name] + args) + "\n")
if name == "sudo":
    args = args[1:] if args[0] == "-S" else args
    if args[:2] == ["test", "-d"]:
        sys.exit(0 if os.environ["CERT_EXISTS"] == "yes" else 1)
    if args[:2] == ["openssl", "x509"]:
        args[args.index("-in") + 1] = os.environ["TEST_CERT"]
        sys.exit(subprocess.run(args).returncode)
    if args[0] in ("mkdir", "rm", "openssl"):
        sys.exit(0)
elif name == "docker":
    if args[0] == "inspect":
        print(os.environ.get("NGINX_STATE", "healthy"))
    elif args[0] == "run":
        sys.exit(int(os.environ.get("CERTBOT_STATUS", "0")))
    sys.exit(0)
elif name == "crontab":
    if args == ["-l"]:
        print("0 3 * * * certbot renew --quiet")
        sys.exit(0)
elif name == "sleep":
    sys.exit(0)
raise SystemExit("Unexpected mocked command: " + repr([name] + args))
'''


class DeploymentCertificates(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.tmp = Path(self.directory.name)
        stub = self.tmp / "command-stub"
        stub.write_text(COMMAND_STUB)
        stub.chmod(0o755)
        for command in ("sudo", "docker", "crontab", "sleep"):
            (self.tmp / command).symlink_to(stub)
        self.log = self.tmp / "commands.jsonl"

    def run_script(self, *, existing=True, hostname="localhost", certbot_status=0,
                   nginx_state="healthy"):
        certificate = self.tmp / "certificate.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", str(self.tmp / "key.pem"), "-out", str(certificate),
             "-days", "1", "-subj", "/CN=" + hostname,
             "-addext", "subjectAltName=DNS:" + hostname],
            check=True, capture_output=True,
        )
        environment = dict(os.environ, PATH=str(self.tmp) + os.pathsep + os.environ["PATH"],
                           APP_SERVER_PASSWORD="test-only", COMMAND_LOG=str(self.log),
                           CERT_EXISTS="yes" if existing else "no", TEST_CERT=str(certificate),
                           CERTBOT_STATUS=str(certbot_status), NGINX_STATE=nginx_state)
        result = subprocess.run(["bash", str(SCRIPT)], env=environment,
                                capture_output=True, text=True, timeout=10)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return result, calls

    def assert_request(self, calls, *, expanded):
        requests = [call for call in calls if call[:2] == ["docker", "run"]]
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual({request[i + 1] for i, arg in enumerate(request) if arg == "-d"}, DOMAINS)
        self.assertEqual(request[request.index("--cert-name") + 1], "lastcallsoftware.com")
        self.assertEqual("--expand" in request, expanded)
        self.assertIn(["docker", "compose", "up", "-d", "--no-build", "nginx"], calls)
        self.assertLess(calls.index(["docker", "compose", "up", "-d", "--no-build", "nginx"]),
                        calls.index(request))

    def test_first_certificate_includes_sandbox(self):
        result, calls = self.run_script(existing=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_request(calls, expanded=False)
        self.assertIn(["docker", "exec", "webspaces-nginx", "nginx", "-s", "reload"], calls)

    def test_missing_hostname_expands_existing_certificate(self):
        result, calls = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_request(calls, expanded=True)
        self.assertFalse(any(call[:3] == ["sudo", "-S", "rm"] for call in calls))
        self.assertIn(["docker", "exec", "webspaces-nginx", "nginx", "-s", "reload"], calls)

    def test_existing_hostname_does_not_request_again(self):
        result, calls = self.run_script(hostname="aisandbox.lastcallsoftware.com")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[:2] == ["docker", "run"] for call in calls))
        self.assertIn("already covers", result.stdout)

    def test_wildcard_coverage_does_not_request_again(self):
        result, calls = self.run_script(hostname="*.lastcallsoftware.com")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[:2] == ["docker", "run"] for call in calls))

    def test_failed_expansion_stops_without_reload_or_certificate_deletion(self):
        result, calls = self.run_script(certbot_status=1)
        self.assertNotEqual(result.returncode, 0)
        self.assert_request(calls, expanded=True)
        self.assertFalse(any(call[:2] == ["docker", "exec"] for call in calls))
        self.assertFalse(any(call[:3] == ["sudo", "-S", "rm"] for call in calls))
        self.assertNotIn("deployment completed successfully", result.stdout)

    def test_nginx_failure_stops_before_certificate_request(self):
        result, calls = self.run_script(nginx_state="exited")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(call[:2] == ["docker", "run"] for call in calls))
        self.assertIn("nginx failed to start", result.stdout)


if __name__ == "__main__":
    unittest.main()
