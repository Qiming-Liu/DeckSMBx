import os
from typing import Optional

# The decky plugin module is located at decky-loader/plugin
# For easy intellisense checkout the decky-loader code repo
# and add the `decky-loader/plugin/imports` path to `python.analysis.extraPaths` in `.vscode/settings.json`
import decky
import asyncio
import json
import re
import shlex
import time

# "[2026-11-26 11:18:00,792][WARNING]: message", as Decky writes plugin logs.
LOG_LINE = re.compile(r"^\[\d{4}-\d{2}-\d{2} (?P<time>\d{2}:\d{2}:\d{2})[,.]\d+\]\[(?P<level>[A-Z]+)\]: ?(?P<message>.*)$")


class Plugin:
    # A normal method. It can be called from the TypeScript side using @decky/api.
    async def add(self, left: int, right: int) -> int:
        return left + right

    # Asyncio-compatible long-running code, executed in a task when the plugin is loaded
    async def _main(self):
        self.settings_path = os.path.join(
            decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")
        self.wsdd_path = os.path.join(
            decky.DECKY_PLUGIN_DIR, "py_modules", "wsdd.py")
        self.hash_path = os.path.join(
            decky.DECKY_PLUGIN_SETTINGS_DIR, "nt_hash")
        self._installing = False
        self._migrate_from_decksmb()
        try:
            self.settings = self._load_setting()
        except Exception as e:
            decky.logger.error(f"Failed to load settings, starting with new ones: {e}")
            self._set_aside_settings()
            self._save_setting(self._default_settings())
        decky.logger.info("main loaded")

    # Function called first during the unload process, utilize this to handle your plugin being stopped, but not
    # completely removed
    async def _unload(self):
        decky.logger.info("Goodnight World!")
        pass

    # Function called after `_unload` during uninstall, utilize this to clean up processes and other remnants of your
    # plugin that may remain on the system
    async def _uninstall(self):
        decky.logger.info("Goodbye World!")
        pass

    async def _run(self, cmd: str, log: bool = True) -> tuple[int, str, str]:
        process = await asyncio.create_subprocess_shell(
            cmd,
            env=self._clean_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await process.communicate()
        assert process.returncode is not None
        if log and process.returncode != 0:
            decky.logger.warning(
                f"cmd failed: {cmd} rc={process.returncode} stderr={stderr.decode().strip()}")
        return process.returncode, stdout.decode().strip(), stderr.decode().strip()

    async def get_smb_status(self) -> dict:
        # get ip
        rcode_ip, ip_out, _ = await self._run("ip route get 1 | awk '{print $7; exit}'")
        if rcode_ip == 0:
            ip = ip_out
        else:
            ip = ""

        smb_active = False
        installed = False
        discovery = {}

        rcode_ins, _, _ = await self._run("which smbd")
        if rcode_ins == 0:
            installed = True
        if installed:
            # check smb active
            _, stdout, _ = await self._run("systemctl is-active smb")
            smb_active = stdout == "active"
            # check wsdd and avahi
            _, out_wsdd, _ = await self._run("systemctl is-active wsdd")
            discovery["wsdd"] = out_wsdd == "active"
            _, out_avahi, _ = await self._run("systemctl is-active avahi-daemon")
            discovery["avahi"] = out_avahi == "active"

        return {
            "installed": installed,
            "active": smb_active,
            "ip": ip,
            "netbios_name": self.settings.get("netbios_name", "steamdeck"),
            "discovery": discovery
        }

    async def install_smb(self) -> dict:
        if self._installing:
            return {"success": False, "error": "Installation already in progress"}
        self._installing = True
        steps = []
        try:
            await decky.emit("install_progress", "Disabling read-only filesystem...")
            rc, stdout, stderr = await self._run("steamos-readonly disable")
            decky.logger.info(
                f"steamos-readonly disable: rc={rc} stdout={stdout} stderr={stderr}")
            if rc != 0:
                return {"success": False, "error": f"Failed to disable read-only: {stdout or stderr}"}
            steps.append("readonly_disabled")

            await decky.emit("install_progress", "Configuring pacman...")
            await self._run(r"sed -i '/^SigLevel = TrustAll$/d' /etc/pacman.conf")
            await self._run(r"sed -i 's/^#\(SigLevel[[:space:]]*=[[:space:]]*Required DatabaseOptional\)/\1/' /etc/pacman.conf")
            await self._run("pacman-key --init")
            await self._run("pacman-key --populate archlinux holo")

            # smb install
            await decky.emit("install_progress", "Installing samba package...")
            await self._run("rm -f /usr/lib/holo/pacmandb/db.lck /var/lib/pacman/db.lck")
            _, readonly_out, _ = await self._run("btrfs property get / ro")
            decky.logger.info(f"btrfs check read only: {readonly_out}")
            if "ro=true" in readonly_out:
                await self._run("btrfs property set / ro false")
                await self._run("mount -o remount,rw /")
            rc, stdout, stderr = await self._run("pacman -Sy --noconfirm samba")
            decky.logger.info(
                f"pacman install samba: rc={rc} stderr={stderr[:200] if stderr else ''}")
            if rc != 0:
                return {"success": False, "error": f"Failed to install samba: {stderr}"}
            steps.append("samba_installed")

            await decky.emit("install_progress", "Configuring samba...")
            if not self.settings.get("shares"):
                self.settings["shares"] = [
                    {"name": "home", "path": "/home/deck", "enabled": True}
                ]
                self._save_setting()
            await self._write_smb_conf()
            steps.append("conf_written")

            # default password
            await decky.emit("install_progress", "Setting default password...")
            process = await asyncio.create_subprocess_exec(
                "smbpasswd", "-a", "-s", "deck",
                env=self._clean_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate(input=b"0000\n0000\n")
            decky.logger.info(
                f"default password result: rc={process.returncode}, stdout={stdout.decode().strip()}, stderr={stderr.decode().strip()}")
            if process.returncode != 0:
                return {"success": False, "error": f"Failed to set default password: {stderr.decode().strip()}"}
            if os.path.exists(self.hash_path):
                with open(self.hash_path, "r") as f:
                    nt_hash = f.read().strip()
                rc, _, _ = await self._run(f"pdbedit -u deck --set-nt-hash={nt_hash}", log=False)
                decky.logger.info(f"restore password: rc={rc}")
            steps.append("password_set")

            await decky.emit("install_progress", "Configuring firewall...")
            await self._run("firewall-cmd --zone=public --add-service=samba --permanent")
            await self._run("firewall-cmd --zone=public --add-service=mdns --permanent")
            await self._run("firewall-cmd --zone=public --add-port=3702/udp --permanent")
            await self._run("firewall-cmd --zone=public --add-port=5357/tcp --permanent")
            await self._run("firewall-cmd --reload")
            steps.append("firewall_configured")

            await decky.emit("install_progress", "Setting up discovery...")
            await self._setup_discovery()
            steps.append("discovery_configured")

            await decky.emit("install_progress", "Starting services...")
            await self._run("systemctl enable smb")
            await self._run("systemctl start smb")
            if os.path.exists("/etc/systemd/system/wsdd.service"):
                await self._run("systemctl enable wsdd")
                await self._run("systemctl start wsdd")

            steps.append("services_started")

            await decky.emit("install_progress", "Installation complete!")
            decky.logger.info("smb install complete")
            return {"success": True, "steps": steps}

        except Exception as e:
            decky.logger.error(f"Install failed: {e}")
            return {"success": False, "error": str(e)}
        finally:
            self._installing = False
            if "readonly_disabled" in steps:
                await self._run("steamos-readonly enable")

    async def uninstall_samba(self) -> dict:
        try:
            _, smb_state, _ = await self._run("systemctl is-active smb")
            for service in ["smb", "wsdd"]:
                await self._run(f"systemctl stop {service}")
                await self._run(f"systemctl disable {service}")

            rc, _, stderr = await self._run("steamos-readonly disable")
            if rc != 0:
                if smb_state == "active":
                    await self.toggle_smb(True)
                return {"success": False, "error": f"Failed to disable read only: {stderr}"}
            try:
                await self._run("rm -f /usr/lib/holo/pacmandb/db.lck /var/lib/pacman/db.lck")
                rc, stdout, stderr = await self._run("pacman -Rns --noconfirm samba")
            finally:
                await self._run("steamos-readonly enable")
            # pacman also fails when a system update already took samba away; then only the rest is left to clean up.
            if rc != 0 and (await self._run("which smbd", log=False))[0] == 0:
                if smb_state == "active":
                    await self.toggle_smb(True)
                return {"success": False, "error": f"Failed to uninstall samba: {stderr or stdout}"}

            self._remove_file("/etc/samba/smb.conf")
            self._remove_file("/etc/avahi/services/smb.service")
            self._remove_file("/etc/systemd/system/wsdd.service")
            await self._remove_dnssd_service()

            await self._run("systemctl daemon-reload")

            return {"success": True}
        except Exception as e:
            decky.logger.error(f"Uninstall failed: {e}")
            return {"success": False, "error": str(e)}

    async def toggle_smb(self, enable: bool) -> dict:
        if enable:
            action = "start"
            boot_action = "enable"
        else:
            action = "stop"
            boot_action = "disable"

        rc, _, stderr = await self._run(f"systemctl {action} smb")
        if rc != 0:
            return {"success": False, "error": stderr}

        await self._run(f"systemctl {boot_action} smb")
        await self._run(f"systemctl {action} wsdd")
        await self._run(f"systemctl {boot_action} wsdd")

        if enable:
            await self._write_dnssd_service()
        else:
            await self._remove_dnssd_service()
        return {"success": True}

    # ssh

    async def _find_ssh_unit(self) -> Optional[str]:
        for unit in ("sshd.service", "ssh.service"):
            rc, out, _ = await self._run(f"systemctl list-unit-files --no-legend {unit}", log=False)
            if rc == 0 and out:
                return unit
        return None

    async def get_ssh_status(self) -> dict:
        unit = await self._find_ssh_unit()
        if not unit:
            return {"available": False, "active": False, "ip": ""}
        _, state, _ = await self._run(f"systemctl is-active {unit}", log=False)
        _, ip, _ = await self._run("ip route get 1 | awk '{print $7; exit}'")
        return {"available": True, "active": state == "active", "ip": ip}

    async def toggle_ssh(self, enable: bool) -> dict:
        unit = await self._find_ssh_unit()
        if not unit:
            return {"success": False, "error": "SSH service not found"}
        # enable/disable too, so the choice survives a reboot
        action = "enable" if enable else "disable"
        rc, _, stderr = await self._run(f"systemctl {action} --now {unit}")
        if rc != 0:
            return {"success": False, "error": stderr or "systemctl failed"}
        return {"success": True}

    async def list_dirs(self, path: str) -> dict:
        try:
            folder_list = []
            for folder in os.scandir(path):
                if not folder.is_dir():
                    continue
                if folder.name.startswith("."):
                    continue
                folder_list.append(folder.name)
            folder_list.sort()
            return {"success": True, "path": path, "dirs": folder_list}

        except PermissionError:
            return {"success": False, "error": "Permission denied"}
        except FileNotFoundError:
            return {"success": False, "error": "Path not found"}

    async def get_shares(self) -> list:
        return self.settings.get("shares", [])

    async def add_share(self, name: str, path: str) -> dict:
        path = os.path.realpath(path)

        shares = self.settings.get("shares", [])
        for s in shares:
            if s["name"].lower() == name.lower():
                return {"success": False, "error": f"Share '{name}' already exists"}

        shares.append({"name": name, "path": path, "enabled": True})
        self.settings["shares"] = shares
        self._save_setting()
        await self._write_smb_conf()
        await self._run("systemctl try-reload-or-restart smb")
        await self._run("smbcontrol all reload-config")
        decky.logger.info("smb restarted because of add share")
        return {"success": True}

    async def set_smb_password(self, password: str) -> dict:
        decky.logger.info(
            f"set_smb_password called")
        try:
            process = await asyncio.create_subprocess_exec(
                "smbpasswd", "-a", "-s", "deck",
                env=self._clean_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            input_data = f"{password}\n{password}\n".encode()
            stdout, stderr = await process.communicate(input=input_data)
            decky.logger.info(
                f"smbpasswd result: rc={process.returncode}, stdout={stdout.decode().strip()}, stderr={stderr.decode().strip()}")
            if process.returncode != 0:
                return {"success": False, "error": stderr.decode().strip()}
            await self._backup_password()
            return {"success": True}
        except Exception as e:
            decky.logger.error(f"Set password failed: {e}")
            return {"success": False, "error": str(e)}

    async def _backup_password(self):
        rc, out, _ = await self._run("pdbedit -L -w -u deck")
        if rc != 0:
            return
        self._write_file(self.hash_path, out.split(":")[3])
        os.chmod(self.hash_path, 0o600)

    async def remove_share(self, name: str) -> dict:

        shares = self.settings.get("shares", [])
        for s in shares:
            if s["name"] == name:
                shares.remove(s)
                decky.logger.info("share removed")
                break

        self.settings["shares"] = shares
        self._save_setting()
        await self._write_smb_conf()
        await self._run("systemctl try-reload-or-restart smb")
        await self._run("smbcontrol all reload-config")
        decky.logger.info("smb restarted because of remove share")
        return {"success": True}

    async def toggle_share(self, name: str, enabled: bool) -> dict:
        shares = self.settings.get("shares", [])
        found = False
        for s in shares:
            if s["name"] == name:
                s["enabled"] = enabled
                found = True
                break

        if not found:
            decky.logger.error(f"Share '{name}' not found")
            return {"success": False, "error": f"Share '{name}' not found"}

        self.settings["shares"] = shares
        self._save_setting()
        await self._write_smb_conf()
        await self._run("systemctl try-reload-or-restart smb")
        await self._run("smbcontrol all reload-config")
        return {"success": True}

    async def _repair_discovery(self):
        # A file from the original DeckSMB still starts wsdd from that plugin's folder, which is gone.
        rewritten = os.path.exists(self.wsdd_path) and self._read_file("/etc/systemd/system/wsdd.service") != self._wsdd_service()
        if rewritten:
            await self._install_wsdd()

        _, smb_state, _ = await self._run("systemctl is-active smb")
        if smb_state != "active":
            return

        if not os.path.exists("/etc/systemd/dnssd/smb.dnssd"):
            await self._write_dnssd_service()
        if os.path.exists("/etc/systemd/system/wsdd.service"):
            await self._run("systemctl enable wsdd")
            _, out, _ = await self._run("systemctl is-active wsdd")
            if out != "active":
                await self._run("systemctl reset-failed wsdd")
                await self._run("systemctl start wsdd")
            elif rewritten:
                await self._run("systemctl restart wsdd")

    async def _stop_discovery(self):
        await self._run("systemctl stop wsdd")
        await self._run("systemctl disable wsdd")
        await self._remove_dnssd_service()

    async def check_and_repair(self) -> dict:
        rc, _, _ = await self._run("which smbd")
        if rc == 0:
            await self._write_smb_conf()
            await self._repair_discovery()
            return {"repaired": True}
        await self._stop_discovery()
        return {"repaired": False}

    async def get_version(self) -> str:
        return decky.DECKY_PLUGIN_VERSION

    async def get_log(self, count: int = 200) -> list:
        """The newest lines of the plugin's current log, split into time, level and message."""
        try:
            names = sorted(os.listdir(decky.DECKY_PLUGIN_LOG_DIR))
            if not names:
                return []
            with open(os.path.join(decky.DECKY_PLUGIN_LOG_DIR, names[-1]), "r", errors="replace") as f:
                raw = f.read().splitlines()
        except Exception as e:
            decky.logger.error(f"Read log failed: {e}")
            return []
        lines = []
        for text in raw:
            match = LOG_LINE.match(text)
            if match:
                lines.append({"time": match["time"], "level": match["level"], "message": match["message"]})
            elif lines:
                # A traceback or other multi-line message: keep it with its line.
                lines[-1]["message"] += "\n" + text
        return lines[-count:]

    async def export_logs(self) -> dict:
        try:
            lines = [
                f"DeckSMB {decky.DECKY_PLUGIN_VERSION}, Decky {decky.DECKY_VERSION}",
                f"password backup: {os.path.exists(self.hash_path)}",
                f"settings: {json.dumps(self.settings)}",
                "",
            ]
            cmds = [
                "cat /etc/os-release",
                "uname -r",
                "smbd -V",
                "systemctl status smb wsdd sshd systemd-resolved firewalld --no-pager",
                "cat /etc/samba/smb.conf",
                "testparm -s",
                "pdbedit -L",
                "ip -4 -br addr",
                "ss -ltunp '( sport = :445 or sport = :139 or sport = :5357 or sport = :3702 )'",
                "firewall-cmd --get-active-zones",
                "firewall-cmd --zone=public --list-all",
                "pacman-conf SigLevel",
                "journalctl -u smb -u wsdd --no-pager -n 300",
            ]
            for share in self.settings.get("shares", []):
                cmds.append(f"ls -ld {shlex.quote(share['path'])}")
            for cmd in cmds:
                rc, out, err = await self._run(cmd, log=False)
                lines.append(f"$ {cmd} (rc={rc})")
                lines.extend([s for s in (out, err) if s])
                lines.append("")
            for name in sorted(os.listdir(decky.DECKY_PLUGIN_LOG_DIR))[-3:]:
                with open(os.path.join(decky.DECKY_PLUGIN_LOG_DIR, name), "r") as f:
                    lines.extend([f"$ cat {name}", f.read(), ""])
            path = time.strftime("/home/deck/Downloads/DeckSMB-log-%Y%m%d-%H%M%S.txt")
            self._write_file(path, "\n".join(lines))
            await self._run(f"chown deck:deck {path}")
            decky.logger.info(f"logs exported to {path}")
            return {"success": True, "path": path}
        except Exception as e:
            decky.logger.error(f"Export logs failed: {e}")
            return {"success": False, "error": str(e)}

    # config write

    async def _write_smb_conf(self):
        netbios = self.settings.get("netbios_name", "steamdeck")
        shares = self.settings.get("shares", [])

        lines = [
            "[global]",
            f" netbios name = {netbios}",
            " logging = systemd",
            " log level = 1 auth_audit:3",
            ""
        ]

        for share in shares:
            if not share.get("enabled", True):
                continue
            lines.extend([
                f"[{share['name']}]",
                f"  comment = {share['name']} directory",
                f"  path = {share['path']}",
                "   browseable = yes",
                "   read only = no",
                "   create mask = 0777",
                "   directory mask = 0777",
                "   force user = deck",
                "   force group = deck",
                "",
            ])
        self._write_file("/etc/samba/smb.conf", "\n".join(lines))

    def _wsdd_service(self) -> str:
        netbios = self.settings.get("netbios_name", "steamdeck")
        return (
            "[Unit]\n"
            "Description=Web Services Dynamic Discovery host daemon\n"
            "After=network-online.target smb.service\n"
            "Wants=network-online.target\n"
            "\n"
            "[Service]\n"
            "Type=simple\n"
            f"ExecStart=/usr/bin/python3 {self.wsdd_path} --shortlog -n {netbios}\n"
            "Restart=on-failure\n"
            "RestartSec=5\n"
            "\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )

    async def _install_wsdd(self):
        self._write_file("/etc/systemd/system/wsdd.service", self._wsdd_service())
        await self._run("systemctl daemon-reload")
        return True

    async def _write_dnssd_service(self):
        content = (
            "[Service]\n"
            "Name=%H\n"
            "Type=_smb._tcp\n"
            "Port=445\n"
        )
        self._write_file("/etc/systemd/dnssd/smb.dnssd", content)
        await self._run("systemctl reload-or-restart systemd-resolved")

    async def _remove_dnssd_service(self):
        if os.path.exists("/etc/systemd/dnssd/smb.dnssd"):
            self._remove_file("/etc/systemd/dnssd/smb.dnssd")
            await self._run("systemctl reload-or-restart systemd-resolved")

    # helpers

    @staticmethod
    def _clean_env() -> dict:
        """
        clean LD_LIBRARY_PATH before run cmd, otherwise wrong realine will be loaded
        """
        env = os.environ.copy()
        env.pop("LD_LIBRARY_PATH", None)
        env.pop("LD_PRELOAD", None)
        return env

    def _write_file(self, path: str, content: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)

    def _read_file(self, path: str) -> Optional[str]:
        try:
            with open(path, "r") as f:
                return f.read()
        except OSError:
            return None

    def _remove_file(self, path: str):
        if os.path.exists(path):
            os.remove(path)

    def _migrate_from_decksmb(self):
        """First start after replacing the original DeckSMB: take over its shares and password backup."""
        old_dir = os.path.join(os.path.dirname(decky.DECKY_PLUGIN_SETTINGS_DIR), "DeckSMB")
        if os.path.exists(self.settings_path) or os.path.realpath(old_dir) == os.path.realpath(decky.DECKY_PLUGIN_SETTINGS_DIR):
            return
        try:
            os.makedirs(decky.DECKY_PLUGIN_SETTINGS_DIR, exist_ok=True)
            for name in ("settings.json", "nt_hash"):
                src = os.path.join(old_dir, name)
                if os.path.exists(src):
                    with open(src, "rb") as f:
                        data = f.read()
                    dst = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, name)
                    with open(dst, "wb") as f:
                        f.write(data)
                    if name == "nt_hash":
                        os.chmod(dst, 0o600)
                    decky.logger.info(f"migrated {name} from DeckSMB")
        except Exception as e:
            decky.logger.error(f"Migration from DeckSMB failed: {e}")

    def _default_settings(self) -> dict:
        return {"shares": [
            {"name": "home", "path": "/home/deck", "enabled": True}
        ], "netbios_name": "steamdeck"}

    @staticmethod
    def _valid_settings(data) -> bool:
        shares = data.get("shares", []) if isinstance(data, dict) else None
        return isinstance(shares, list) and all(
            isinstance(s, dict) and isinstance(s.get("name"), str) and isinstance(s.get("path"), str) for s in shares)

    def _set_aside_settings(self):
        """Keep a settings file that cannot be read as settings.json.broken."""
        try:
            if os.path.exists(self.settings_path):
                os.replace(self.settings_path, self.settings_path + ".broken")
        except OSError as e:
            decky.logger.error(f"Keeping the broken settings failed: {e}")

    def _load_setting(self) -> dict:
        for path in [self.settings_path, os.path.join(decky.DECKY_PLUGIN_DIR, "settings.json")]:
            if os.path.exists(path):
                with open(path, "r") as f:
                    data = json.load(f)
                if self._valid_settings(data):
                    return data
                raise ValueError(f"Invalid settings format in {path}")

        decky.logger.warning("No settings found, writing new settings")
        settings = self._default_settings()
        self._save_setting(settings)
        return settings

    def _save_setting(self, settings: Optional[dict] = None):

        if settings is not None:
            self.settings = settings
        folder = os.path.dirname(self.settings_path)
        os.makedirs(folder, exist_ok=True)
        # Written beside it and swapped in, so losing power halfway leaves the old file whole.
        temp = self.settings_path + ".tmp"
        with open(temp, "w") as f:
            json.dump(self.settings, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        owner = os.stat(folder)
        os.chown(temp, owner.st_uid, owner.st_gid)
        os.replace(temp, self.settings_path)

    async def _setup_discovery(self):

        await self._write_dnssd_service()
        await self._install_wsdd()
