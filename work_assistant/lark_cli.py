"""Official lark-cli adapter; credentials stay in the CLI's selected securestore."""
import json
import os
import re
import shutil
import time
import urllib.parse
import weakref
from pathlib import Path
from .feishu import Feishu, APIError, AmbiguousError, document_settings
from .process import execute, ProcessLaunchError
from .util import dumps


# Partition injected transports without retaining their inputs or outputs.
_AUTH_CACHE = weakref.WeakKeyDictionary()
_AUTH_TTL = 600


def validate(settings, base):
    document_settings(settings)
    kind = settings.get("transport", "http")
    if kind not in {"http", "lark_cli"}:
        raise ValueError("publisher transport must be http or lark_cli")
    if kind != "lark_cli":
        return
    if settings.get("mode") != "app":
        raise ValueError("lark_cli transport supports app mode only")
    argv = settings.get("cli_argv", ["lark-cli"])
    if type(argv) is not list or not argv or any(type(a) is not str or not a or "\x00" in a for a in argv):
        raise ValueError("publisher cli_argv must be a nonempty string array")
    argv = list(argv)
    def resolve(value):
        path = Path(value).expanduser()
        return str((Path(base) / path).resolve() if not path.is_absolute() else path.resolve())
    if "/" in argv[0] or argv[0].startswith("~"):
        argv[0] = resolve(argv[0])
    directory = settings.get("cli_config_dir")
    if type(directory) is not str or not directory or "\x00" in directory:
        raise ValueError("lark_cli requires cli_config_dir")
    app = settings.get("expected_app_id")
    if type(app) is not str or not re.fullmatch(r"cli_[A-Za-z0-9_-]+", app):
        raise ValueError("lark_cli requires a fixed expected_app_id")
    profile = settings.get("cli_profile")
    if profile is not None and (type(profile) is not str or not profile or "\x00" in profile):
        raise ValueError("invalid cli_profile")
    timeout = settings.get("cli_timeout", 30)
    if type(timeout) not in (int, float) or not 0 < timeout <= 300:
        raise ValueError("cli_timeout must be between 0 and 300 seconds")
    settings.update(cli_argv=argv, cli_config_dir=resolve(directory), cli_timeout=timeout)


def isolated_environment(settings):
    # A complete allowlist prevents unknown future credential/provider overrides as
    # well as current LARK*, OPENCLAW*, HERMES* and FEISHU* ambient identity inputs.
    keys = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TMP", "TEMP",
            "SYSTEMROOT", "SystemRoot", "WINDIR", "USERPROFILE", "LOCALAPPDATA",
            "APPDATA", "LANG", "TZ", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"}
    # Standard network proxies only route traffic; some networks reset direct Feishu
    # token requests. CLI-specific auth/credential proxies stay excluded.
    keys |= {"HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
             "https_proxy", "http_proxy", "all_proxy", "no_proxy"}
    env = {k: v for k, v in os.environ.items() if k in keys or k.startswith("LC_")}
    env.update(LARKSUITE_CLI_CONFIG_DIR=settings["cli_config_dir"],
               LARKSUITE_CLI_NO_UPDATE_NOTIFIER="1", LARKSUITE_CLI_NO_SKILLS_NOTIFIER="1")
    return env


_DEFINITE = {"validation": {"invalid_argument", "failed_precondition", "command_unavailable"},
            "authentication": {"token_missing", "token_invalid", "token_expired", "dpop_key_missing", "dpop_proof_failed"},
            "authorization": {"missing_scope", "user_unauthorized", "app_scope_not_applied",
                              "token_scope_insufficient", "app_unavailable", "app_disabled", "permission_denied"},
            "config": {"invalid_client", "invalid_config", "not_configured"},
            "api": {"invalid_parameters", "ownership_mismatch", "cross_tenant", "cross_brand"}}
# Diagnostic categories never extend the list of definite rejections.
_ERROR_TYPES = set(_DEFINITE) | {"network"}
_ERROR_SUBTYPES = set().union(*_DEFINITE.values()) | {"transport", "server_error", "timeout", "rate_limited"}


def error_labels(error):
    """Allowlist short CLI enums. A token or identifier can also look like an enum."""
    labels = {}
    if type(error) is not dict:
        return labels
    for name, choices in (("type", _ERROR_TYPES), ("subtype", _ERROR_SUBTYPES)):
        value = error.get(name)
        if name in error:
            labels[name] = value if type(value) is str and value in choices else "unlisted"
    code = error.get("code")
    if type(code) is int and -(2**31) <= code < 2**31:
        labels["code"] = code
    return labels


class ValidationError(APIError):
    """A rejected CLI argument or invalid resource receipt cannot be retried."""


class CLITimeoutError(AmbiguousError):
    """The process exceeded its deadline, with no guarantee about remote effects."""


class LarkCLI(Feishu):
    def __init__(self, settings, process=None):
        settings = dict(settings)
        validate(settings, Path.cwd())
        super().__init__(settings)
        self.process = process or execute
        self.argv = list(settings["cli_argv"])
        if settings.get("cli_profile"):
            self.argv += ["--profile", settings["cli_profile"]]
        self.environment = isolated_environment(settings)
        self.authenticated = False
        self.read_deadline = None

    def app_id(self):
        return self.settings["expected_app_id"]

    def _run(self, args, body=None, cwd=None):
        timeout = self.settings["cli_timeout"]
        if self.read_deadline is not None:
            timeout = min(timeout, self.read_deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("image budget exhausted")
        try:
            result = self.process(self.argv + args, dumps(body) if body is not None else "",
                cwd=cwd or self.settings["cli_config_dir"], env=self.environment,
                inherit_env=False, timeout=timeout, max_bytes=4 * 1024 * 1024)
        except ProcessLaunchError:
            raise APIError("lark_cli could not start; no request was launched") from None
        except (OSError, ValueError):
            raise AmbiguousError("lark_cli interrupted; inspect remote state before retry") from None
        if result.timed_out:
            raise CLITimeoutError("lark_cli timeout; no automatic retry")
        if result.truncated or result.returncode < 0 or result.invalid_utf8:
            failure = AmbiguousError("lark_cli interruption, output limit or invalid UTF-8; no automatic retry")
            # The runner may kill the process when it reaches the output limit.
            failure.cli_process = "truncated" if result.truncated else "killed" if result.returncode < 0 else "invalid_utf8"
            raise failure
        return result

    @staticmethod
    def _json(raw):
        def pairs(items):
            value = {}
            for key, item in items:
                if key in value:
                    raise ValueError("duplicate JSON key")
                value[key] = item
            return value
        def constant(_):
            raise ValueError("non-finite JSON constant")
        try:
            return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
        except (ValueError, TypeError):
            raise AmbiguousError("lark_cli returned invalid JSON; inspect remote state") from None

    @staticmethod
    def _reject(result):
        # Only explicit, typed rejections establish that an operation was refused.
        try:
            envelope = LarkCLI._json(result.stderr)
        except AmbiguousError as failure:
            failure.cli_unparsed = True
            raise
        error = envelope.get("error") if type(envelope) is dict else None
        failure = AmbiguousError("lark_cli request failed without a definite rejection; inspect remote state")
        if (type(envelope) is dict and envelope.get("ok") is False and
                envelope.get("identity") in (None, "bot") and type(error) is dict):
            category, subtype = error.get("type"), error.get("subtype")
            labels = error_labels(error)
            if (not error.get("retryable") and isinstance(category, str) and isinstance(subtype, str)
                    and subtype in _DEFINITE.get(category, set())):
                suffix = " code=%s" % labels["code"] if "code" in labels else ""
                exc = ValidationError if category == "validation" or subtype == "invalid_parameters" else APIError
                failure = exc("lark_cli rejected request: %s/%s%s" % (category, subtype, suffix))
            failure.cli_error = labels
            if "type" not in error and "subtype" not in error:
                failure.cli_unparsed = True
        else:
            failure.cli_unparsed = True
        raise failure

    def check_configuration(self):
        result = self._run(["config", "show"])
        if result.returncode != 0:
            self._reject(result)
        config = self._json(result.stdout)
        if type(config) is not dict or config.get("appId") != self.app_id() or config.get("brand") != "feishu":
            raise ValidationError("lark_cli selected App ID/brand does not match configured Feishu application")
        return True

    def _preflight_read(self, read, remaining):
        for delay in (1, 3, None):
            try:
                return read()
            except ValidationError:
                raise
            except (AmbiguousError, APIError):
                if delay is None:
                    raise
                if self.read_deadline is not None and time.monotonic() + delay >= self.read_deadline:
                    raise TimeoutError("image budget exhausted") from None
                left = remaining() if remaining else None
                if left is not None and left <= delay:
                    raise TimeoutError("authentication budget exhausted") from None
                time.sleep(delay)

    def authenticate(self, *, remaining=None):
        # Never cross a write-ahead intent to refresh an already checked client.
        if self.authenticated:
            return
        config = os.path.realpath(os.path.join(self.settings["cli_config_dir"], "config.json"))
        try:
            info = os.stat(config)
            version = (info.st_mtime_ns, info.st_size, info.st_ino)
        except FileNotFoundError:
            version = None
        binary = shutil.which(self.argv[0], path=self.environment.get("PATH"))
        key = (os.getpid(), self.settings["cli_config_dir"], config, version, self.settings.get("cli_profile"),
               self.app_id(), tuple(self.argv), os.path.realpath(binary) if binary else None)
        runner = getattr(self.process, "__wrapped__", self.process)
        try:
            cache = _AUTH_CACHE.setdefault(runner, {})
        except TypeError:  # Some injected callables cannot be weakly referenced.
            cache = {}
        if cache.get(key, 0) <= time.monotonic():
            cache.pop(key, None)
            try:
                self._preflight_read(self.check_configuration, remaining)
                self._preflight_read(lambda: self._api("GET", "/bot/v3/info"), remaining)
            except AmbiguousError:
                raise APIError("lark_cli authentication preflight failed before any publication request; check doctor/config and bot permissions") from None
            cache[key] = time.monotonic() + _AUTH_TTL
        self.authenticated = True

    def _api(self, method, path, body=None):
        parsed = urllib.parse.urlsplit(path)
        if parsed.scheme or parsed.netloc or parsed.fragment or not parsed.path.startswith("/"):
            raise APIError("invalid Feishu API path")
        args = ["api", method, "/open-apis" + parsed.path, "--as", "bot", "--format", "json"]
        if parsed.query:
            pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
            if len(dict(pairs)) != len(pairs):
                raise APIError("duplicate API query keys")
            args += ["--params", dumps(dict(pairs))]
        if body is not None:
            args += ["--data", "-"]
        time.sleep(max(0, 0.4 - (time.monotonic() - self.last_request)))
        result = self._run(args, body)
        self.last_request = time.monotonic()
        if result.returncode != 0:
            self._reject(result)
        value = self._json(result.stdout)
        if (type(value) is not dict or value.get("ok") is not True or value.get("identity") != "bot" or
                value.get("dry_run", False) is not False or type(value.get("data")) is not dict):
            raise AmbiguousError("invalid lark_cli success envelope; inspect remote state")
        return value["data"]

    def request(self, method, path, body=None):
        self.authenticate()
        return self._api(method, path, body)

    def download_image(self, message_id, key, output):
        return self._download(message_id, key, output, "image")

    def download_file(self, message_id, key, output):
        return self._download(message_id, key, output, "file")

    def _download(self, message_id, key, output, kind):
        """The CLI writes binary data and returns a bare file receipt."""
        if not re.fullmatch(r"om_[A-Za-z0-9_-]{1,200}", message_id) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", key):
            raise ValidationError("invalid image source")
        self.authenticate()
        output = Path(output)
        path = "/open-apis/im/v1/messages/" + message_id + "/resources/" + key
        result = self._run(["api", "GET", path, "--params", dumps({"type": kind}),
                            "--as", "bot", "-o", output.name], cwd=str(output.parent))
        if result.returncode:
            self._reject(result)
        receipt = self._json(result.stdout)
        if (type(receipt) is not dict or type(receipt.get("saved_path")) is not str
                or (output.parent / receipt["saved_path"]).resolve() != output.resolve()
                or type(receipt.get("size_bytes")) is not int or receipt["size_bytes"] != output.stat().st_size):
            raise ValidationError("invalid image download receipt")

    def diagnose(self):
        installed = bool(shutil.which(self.argv[0]))
        result = {"transport": "lark_cli", "mode": "app", "installed": installed,
                  "app_id_matches": False, "configured": False, "live_tested": False,
                  "authentication": "not tested; config show only"}
        if installed:
            try:
                self.check_configuration()
                result.update(app_id_matches=True, configured=bool(self.env("receive_id_env", False)))
            except (APIError, AmbiguousError):
                result["diagnostic"] = "CLI configuration unavailable or App ID/brand mismatch; no API requests sent"
        return result
