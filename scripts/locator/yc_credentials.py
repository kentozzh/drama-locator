"""Personal YC settings. Never combine a saved password with another endpoint."""

import getpass
import json
import os
import re
import sys
import warnings

_SERVICE = "drama-locator.yc.v1"
_ACCOUNT = "connection"
_FIELDS = ("HOST", "DATABASE", "USER", "PASSWORD", "PORT")
_MISSING = (
    "请在本机交互终端运行 yc-setup，输入个人 YC 只读账号和密码，勿在聊天中发送。"
    "也可通过 YC_MYSQL_HOST、YC_MYSQL_DATABASE、YC_MYSQL_USER、YC_MYSQL_PASSWORD 配置。"
)


def _vault():
    # Select the OS backend explicitly. Never fall back to a plaintext keyring.
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring

        vault = WinVaultKeyring()
        vault.persist = "local machine"
        return vault
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
    else:
        from keyring.backends.SecretService import Keyring
    return Keyring()


def _stored(action, values=None):
    try:
        vault = _vault()
        if action == "save":
            vault.set_password(_SERVICE, _ACCOUNT, json.dumps(values))
            return
        raw = vault.get_password(_SERVICE, _ACCOUNT)
        if action == "forget":
            if raw is not None:
                vault.delete_password(_SERVICE, _ACCOUNT)
            return
        if raw is None:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != set(_FIELDS):
            raise ValueError()
        return data
    except Exception:
        raise ValueError("无法使用系统凭据管理器，请检查 keyring 和系统密钥环。" + _MISSING) from None


def _validate(data):
    if not all(isinstance(data[k], str) and data[k].strip() for k in _FIELDS):
        raise ValueError(_MISSING)
    port = data["PORT"]
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("请检查 YC_MYSQL_PORT")
    if not re.fullmatch(r"[\w-]{1,64}", data["DATABASE"]):
        raise ValueError("请检查 YC_MYSQL_DATABASE")
    return data


def _prompt():
    if not sys.stdin or not sys.stdin.isatty():
        raise ValueError(_MISSING)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return _validate(dict(
                HOST=input("YC 数据库主机：").strip(),
                PORT=input("端口 [3306]：").strip() or "3306",
                DATABASE=input("库名：").strip(),
                USER=input("个人 YC 只读账号：").strip(),
                PASSWORD=getpass.getpass("密码（输入不显示）："),
            ))
    except EOFError:
        raise ValueError(_MISSING) from None
    except (KeyboardInterrupt, OSError, getpass.GetPassWarning):
        raise ValueError("已取消 YC 输入或终端无法隐藏密码，未保存。") from None


def _configured():
    env = {k: os.getenv("YC_MYSQL_" + k) for k in _FIELDS}
    if any(v is not None for v in env.values()):
        if not env["PORT"]:
            env["PORT"] = "3306"
        if not all(env.values()):
            raise ValueError("YC 环境变量不完整，请补全或清除后再用系统凭据。" + _MISSING)
        return _validate(env), "environment"
    data = _stored("read")
    return (_validate(data), "keyring") if data is not None else (None, "missing")


def resolve():
    data, _ = _configured()
    return data or _prompt()


def manage(command):
    if command == "yc-forget":
        _stored("forget")
        return {"yc": "removed", "message": "已清除本机保存的 YC 配置，不影响环境变量。"}
    if command == "yc-setup":
        if any(os.getenv("YC_MYSQL_" + k) is not None for k in _FIELDS):
            raise ValueError("当前环境变量优先，请先清除 YC 连接环境变量再运行 yc-setup。")
        _stored("save", _prompt())
        return {"yc": "saved", "message": "已保存到系统凭据管理器，尚未测试连接。"}
    data, source = _configured()
    return {"yc": source, "message": "已配置，尚未测试连接。" if data else _MISSING}
