from __future__ import annotations

import json
import os
import time
from functools import partial
from pathlib import Path
from shutil import rmtree

import sublime
from LSP.plugin import (
    LspPlugin,
    LspTextCommand,
    Notification,
    OnPreStartContext,
    Request,
    Session,
    uri_from_view,
)
from lsp_utils import (
    InstallDirectory,
    PlatformAssets,
    download_and_extract_github_asset,
    fetch_latest_github_release_tag,
    select_platform_asset,
)

__all__ = [
    "TaploAssignSchemaCommand",
    "TaploCopyAsJsonCommand",
    "TaploPasteAsJsonCommand",
    "TaploPasteAsTomlCommand",
    "TaploPlugin",
    "plugin_loaded",
    "plugin_unloaded",
]

PACKAGE_NAME = str(__spec__.parent)
REPOSITORY = "tamasfe/taplo"
ASSETS: PlatformAssets = {
    "linux-arm64": "taplo-linux-aarch64.gz",
    "linux-x32": "taplo-linux-x86.gz",
    "linux-x64": "taplo-linux-x86_64.gz",
    "osx-arm64": "taplo-darwin-aarch64.gz",
    "osx-x64": "taplo-darwin-x86_64.gz",
    "windows-arm64": "taplo-windows-aarch64.gz",
    "windows-x32": "taplo-windows-x86.gz",
    "windows-x64": "taplo-windows-x86_64.gz",
}
BINARY = "taplo.exe" if sublime.platform() == "windows" else "taplo"


class TaploPlugin(LspPlugin):
    # ---- public API methods ----

    @classmethod
    def on_pre_start_async(cls, context: OnPreStartContext) -> None:
        configuration = context.configuration

        requested_server_version = str(configuration.root_settings.get("server_version", "latest"))
        server_version = cls.resolve_server_version(requested_server_version)
        asset = select_platform_asset(ASSETS)
        install_dir = InstallDirectory(cls.plugin_storage_path, "server", server_version, asset)
        server_dir = install_dir.install(
            partial(cls.download_server, server_version, asset)
        )
        cls.remove_legacy_installation()

        context.variables.update({
            "server_file": str(server_dir / BINARY),
            "server_path": cls.storage_path()
        })
        # ensure configured cache path exists, as taplo doesn't do that itself.
        cache_path = os.path.normpath(configuration.initialization_options.get("cachePath"))
        cache_path = str(sublime.expand_variables(cache_path, context.variables))
        os.makedirs(cache_path, exist_ok=True)

    @classmethod
    def resolve_server_version(cls, requested_server_version: str) -> str:
        """Return the server version to use, checking for a new release at most once a week."""
        if requested_server_version != "latest":
            return requested_server_version
        next_update_check, latest_server_version = cls.load_metadata()
        if latest_server_version and int(time.time()) < next_update_check:
            return latest_server_version
        try:
            latest_server_version = fetch_latest_github_release_tag(REPOSITORY)
        except Exception:
            if not latest_server_version:
                raise
            cls.save_metadata(False, latest_server_version)
            return latest_server_version
        cls.save_metadata(True, latest_server_version)
        return latest_server_version

    @staticmethod
    def download_server(version: str, asset: str, path: Path) -> None:
        # The asset is a gzipped binary, which is decompressed into `BINARY`.
        download_and_extract_github_asset(
            REPOSITORY, version, asset, path, filename=f"{BINARY}.gz", executables=[BINARY]
        )

    @classmethod
    def remove_legacy_installation(cls) -> None:
        """Remove the server that previous releases downloaded directly into the package storage."""
        try:
            (cls.plugin_storage_path / BINARY).unlink()
        except OSError:
            pass  # Already removed, or still in use (on Windows) and retried on the next start.

    # ---- internal methods -----

    @classmethod
    def cleanup(cls) -> None:
        try:
            from package_control import events  # type: ignore

            if events.remove(PACKAGE_NAME):
                sublime.set_timeout_async(cls.remove_storage_path, 1000)
        except ImportError:
            pass  # Package Control is not required.

    @classmethod
    def remove_storage_path(cls):
        storage_path = cls.storage_path()
        # Enable long path support on on Windows
        # to avoid errors when cleaning up paths with more than 256 chars.
        # see: https://stackoverflow.com/a/14076169/4643765
        # see: https://learn.microsoft.com/en-us/windows/win32/fileio/maximum-file-path-limitation
        if sublime.platform() == "windows":
            storage_path = Rf"\\?\{storage_path}"

        rmtree(storage_path, ignore_errors=True)

    @classmethod
    def storage_path(cls) -> str:
        return str(cls.plugin_storage_path)

    @classmethod
    def metadata_file(cls) -> str:
        return os.path.join(cls.storage_path(), "update.json")

    @classmethod
    def load_metadata(cls) -> tuple[int, str]:
        try:
            with open(cls.metadata_file()) as fobj:
                data = json.load(fobj)
                return int(data["timestamp"]), data["version"]
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            return 0, ""

    @classmethod
    def save_metadata(cls, success: bool, version: str) -> None:
        next_run_delay = (7 * 24 * 60 * 60) if success else (6 * 60 * 60)
        os.makedirs(cls.storage_path(), exist_ok=True)
        with open(cls.metadata_file(), "w") as fobj:
            json.dump(
                {
                    "timestamp": int(time.time()) + next_run_delay,
                    "version": version,
                },
                fp=fobj,
            )


class TaploAssignSchemaCommand(LspTextCommand):
    """
    This class implements the `taplo_assign_schema` command.

    The command requests a list of available JSON schemas from taplo language server
    and presents them in a quick panel. Selected schema is assigned to open document.
    """

    def run(self, _: sublime.Edit) -> None:
        session = self.session_by_name()
        if session:
            session.send_request(
                request=Request(
                    method="taplo/listSchemas",
                    params={"documentUri": uri_from_view(self.view)},
                    view=self.view,
                ),
                on_result=partial(self.prompt, session),
            )

    def prompt(self, session: Session, response: dict) -> None:
        window = self.view.window()
        if window:
            window.show_quick_panel(
                items=[
                    sublime.QuickPanelItem(
                        trigger=schema["meta"]["name"],
                        annotation=schema["meta"]["description"],
                        details=schema["url"],
                    )
                    for schema in response["schemas"]
                ],
                on_select=partial(self.apply, session, response["schemas"]),
            )

    def apply(self, session: Session, schemas: list[dict], index: int) -> None:
        if index >= 0:
            document_uri = uri_from_view(self.view)
            schema = schemas[index]
            session.send_notification(
                Notification(
                    method="taplo/associateSchema",
                    params={
                        "documentUri": document_uri,
                        "schemaUri": schema["url"],
                        "rule": {"url": document_uri},
                        "meta": schema["meta"],
                    },
                )
            )


class TaploCopyAsJsonCommand(LspTextCommand):
    """
    This class implements the `taplo_copy_as_json` command.

    The command copies selected TOML content to clipboard as JSON.
    """

    def run(self, _: sublime.Edit) -> None:
        text = ""
        sels = self.view.sel()
        if sels:
            for sel in sels:
                if not sel.empty():
                    text += self.view.substr(sel)

        if not text:
            sel = sublime.Region(0, self.view.size())
            text = self.view.substr(sel)

        if not text:
            window = self.view.window()
            if window:
                window.status_message("No text to copy!")
            return

        session = self.session_by_name()
        if not session:
            window = self.view.window()
            if window:
                window.status_message("No language server session!")
            return

        session.send_request(
            request=Request(
                method="taplo/convertToJson",
                params={"text": text},
                view=self.view,
            ),
            on_result=self.set_clipboard,
        )

    def set_clipboard(self, response: dict[str, str]) -> None:
        error = response.get("error")
        if error:
            sublime.error_message(f"Failed to convert to JSON:\n\n{error}")
            return

        text = response.get("text")
        if not text:
            sublime.error_message("Converted content is empty, but it shouldn't!")
            return

        sublime.set_clipboard(text)


class TaploPasteAsJsonCommand(LspTextCommand):
    """
    This class implements the `taplo_paste_as_json` command.

    The command inserts TOML clipboard content at caret location(s) as JSON.
    """

    def run(self, _: sublime.Edit) -> None:
        sublime.get_clipboard_async(callback=self.convert)

    def convert(self, text: str) -> None:
        text = text.strip()
        if not text:
            window = self.view.window()
            if window:
                window.status_message("No text to paste!")
            return

        session = self.session_by_name()
        if not session:
            window = self.view.window()
            if window:
                window.status_message("No language server session!")
            return

        session.send_request(
            request=Request(
                method="taplo/convertToJson",
                params={"text": text},
                view=self.view,
            ),
            on_result=self.paste_result,
        )

    def paste_result(self, response: dict[str, str]) -> None:
        error = response.get("error")
        if error:
            sublime.error_message(f"Failed to convert to JSON:\n\n{error}")
            return

        text = response.get("text")
        if not text:
            sublime.error_message("Converted content is empty, but it shouldn't!")
            return

        self.view.run_command("insert", {"characters": text})


class TaploPasteAsTomlCommand(LspTextCommand):
    """
    This class implements the `taplo_paste_as_toml` command.

    The command inserts JSON clipboard content at caret location(s) as TOML.
    """

    def run(self, _: sublime.Edit) -> None:
        sublime.get_clipboard_async(callback=self.convert)

    def convert(self, text: str) -> None:
        text = text.strip()
        if not text:
            window = self.view.window()
            if window:
                window.status_message("No text to paste!")
            return

        session = self.session_by_name()
        if not session:
            window = self.view.window()
            if window:
                window.status_message("No language server session!")
            return

        session.send_request(
            request=Request(
                method="taplo/convertToToml",
                params={"text": text},
                view=self.view,
            ),
            on_result=self.paste_result,
        )

    def paste_result(self, response: dict[str, str]) -> None:
        error = response.get("error")
        if error:
            sublime.error_message(f"Failed to convert to TOML:\n\n{error}")
            return

        text = response.get("text")
        if not text:
            sublime.error_message("Converted content is empty, but it shouldn't!")
            return

        self.view.run_command("insert", {"characters": text})


def plugin_loaded() -> None:
    TaploPlugin.register()


def plugin_unloaded() -> None:
    TaploPlugin.cleanup()
    TaploPlugin.unregister()
