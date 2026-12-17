import argparse
import json
import os
import shutil
import sqlite3
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path

from .dry_run import replay, workflow_for
from .project_replay import replay_project
from .recall import (
    CAPTURE_SECONDS, HOST_APPROVAL_CAPTURE_SECONDS, HOST_APPROVAL_WAIT_SECONDS,
    MAX_HOST_APPROVAL_WAIT_SECONDS, RecallClient, RecallError, load_recall_profile,
)
from .seatalk import SeaTalkClient, SeaTalkConfig, SeaTalkError, SeaTalkHandler, SeaTalkSmoke
from .seatalk_keychain import app_secret as keychain_app_secret, recall_key
from .seatalk_setup import receive_local_credentials
from .seatalk_socket import ConnectionRejected, serve as serve_socket
from .skills.project_progress.materials import WorkspaceReader, material_link
from .team_pilot import TeamPilot, load_private_users, resident_lock
from .team_credit import TeamCredit
from .thread_replay import replay_threads
from .trial import LiveTrial
from .webhooks import Handler, running_server
from .workspace_replay import AtlasWorkspace, replay_workspace
from .zoom_oauth import DEFAULT_CREDENTIALS, ZoomError, ZoomOAuth, authorize_for_local_use


def main():
    with ExitStack() as resources:
        run(resources)


def run(resources):
    parser = argparse.ArgumentParser(description="mtgbuddy local meeting assistant")
    commands = parser.add_subparsers(dest="command", required=True)
    dry_run = commands.add_parser("dry-run", help="Run the local HTTP replay")
    dry_run.add_argument("--state-dir", type=Path, default=Path(".local/dry-runs"))
    project_run = commands.add_parser("project-dry-run", help="Replay B with two mock meetings and three private notes")
    project_run.add_argument("--state-dir", type=Path, default=Path(".local/project-dry-runs"))
    workspace_run = commands.add_parser("workspace-dry-run", help="Replay Atlas Docs, Sheets and PDF import and refresh")
    workspace_run.add_argument("--state-dir", type=Path, default=Path(".local/workspace-dry-runs"))
    thread_run = commands.add_parser("thread-dry-run", help="Replay binding and incremental sync for one SeaTalk thread")
    thread_run.add_argument("--state-dir", type=Path, default=Path(".local/thread-dry-runs"))
    server = commands.add_parser("serve", help="Run loopback fixture webhooks")
    server.add_argument("--state-dir", type=Path, default=Path(".local/server"))
    server.add_argument("--port", type=int, default=8765)
    server.add_argument("--automatic-notes", action="store_true", help="Set the initial fixture policy")
    server.add_argument("--projects", action="store_true", help="Enable project routing in the local replay server")
    live = commands.add_parser("seatalk", help="Run a real SeaTalk private-chat smoke endpoint")
    live.add_argument("--state-dir", type=Path, default=Path(".local/seatalk-live"))
    live.add_argument("--port", type=int, default=8766)
    live.add_argument("--configure-app", metavar="APP_ID", help="Collect credentials through a one-use local page")
    pilot = commands.add_parser("project-seatalk", help="Run the project pilot for the verified owner and approved users")
    pilot.add_argument("--state-dir", type=Path, default=Path(".local/project-seatalk-live"))
    pilot.add_argument("--seatalk-state-dir", type=Path, default=Path(".local/seatalk-live"))
    pilot.add_argument("--port", type=int, default=8766)
    pilot.add_argument("--configure-app", metavar="APP_ID", help="Collect SeaTalk credentials on a one-use local page")
    pilot.add_argument("--websocket", action="store_true", help="Receive via SeaTalk WebSocket without a public callback")
    pilot.add_argument("--app-id", help="App ID for the saved WebSocket credential")
    pilot.add_argument("--keychain-helper", type=Path, default=Path(".local/bin/mtgbuddy-seatalk-keychain"),
                       help="Path to the native macOS Keychain helper")
    pilot.add_argument("--codex-executable", type=Path, help="Absolute Codex CLI path for login services")
    pilot.add_argument("--private-tasks", action="store_true",
                       help="Use private task threads, slash management and explicit dispatch confirmation")
    pilot.add_argument("--private-intent", action="store_true",
                       help="Use workspace Codex for redacted private language and intent classification")
    pilot.add_argument("--private-users", type=Path, metavar="EMPLOYEE_LIST",
                       help="Local JSON list of employee emails or codes allowed to use private chat")
    pilot.add_argument("--sample-meetings", action="store_true", help="Accept the two known sample transcripts in this directory")
    dispatch = pilot.add_mutually_exclusive_group()
    dispatch.add_argument("--recall-profile", type=Path, metavar="ONE_MEETING_APPROVAL",
                          help="Permit one approved Zoom dispatch for its specified user or the verified owner")
    dispatch.add_argument("--team-recall", action="store_true",
                          help="Use the existing prepaid team ledger and macOS Keychain for private Zoom requests")
    workspace_mode = pilot.add_mutually_exclusive_group()
    workspace_mode.add_argument("--sample-materials", action="store_true", help="Use three synthetic Atlas files")
    workspace_mode.add_argument("--workspace-materials", action="store_true", help="Use an authorized Google access token")
    pilot.add_argument("--workspace-allow-link", action="append", metavar="LINK",
                       help="Read only this Google file or Sheets tab. Repeat to allow each test file")
    pilot.add_argument("--pdf-uploads", nargs="*", metavar="NAME",
                       help="Accept PDF attachments in approved private chats, optionally limited by exact filenames")
    pilot.add_argument("--multi-thread", action="store_true",
                       help="Enable per-user project thread bindings and preserve the optional legacy route")
    pilot.add_argument("--thread-sync", metavar="ROOT_LINK", help="Configure the original user's approved thread (exclusive unless --multi-thread)")
    pilot.add_argument("--thread-route", type=Path, metavar="VERIFIED_ROUTE",
                       help="Use the verified callback group and thread IDs for the allowed root link")
    pilot.add_argument("--group-profile", type=Path, metavar="APPROVED_GROUP",
                       help="Permit incremental reads only from this separately approved group")
    pilot.add_argument("--thread-read", action="store_true",
                       help="Allow manual backfill using the single-thread API permission")
    trial = commands.add_parser("trial", help="Accept one approved live Zoom meeting from the bound SeaTalk owner")
    trial.add_argument("--state-dir", type=Path, required=True, help="Private directory for one trial and its receipts")
    trial.add_argument("--seatalk-state-dir", type=Path, default=Path(".local/seatalk-live"))
    trial.add_argument("--port", type=int, default=8766)
    project_mode = trial.add_mutually_exclusive_group()
    project_mode.add_argument("--workspace-materials", action="store_true",
                              help="Enable the read-only Workspace prototype for the bound owner")
    project_mode.add_argument("--projects", action="store_true",
                              help="Enable project tracking from meetings and notes for the bound owner")
    trial.add_argument("--recording-limit-seconds", type=int,
                       help=f"Trial-only capture limit in seconds (default {HOST_APPROVAL_CAPTURE_SECONDS} "
                            f"for Shop Agent recording; maximum {CAPTURE_SECONDS})")
    trial.add_argument("--configure-app", metavar="APP_ID", help="Collect trial credentials on a one-use local page")
    recording_mode = trial.add_mutually_exclusive_group()
    recording_mode.add_argument("--automatic-recording", action="store_true",
                                help="Require Zoom OAuth preauthorization before dispatch")
    recording_mode.add_argument("--request-recording-permission", action="store_true",
                                help="Ask the Zoom host to approve recording after the bot joins")
    recording_mode.add_argument("--shop-agent-recording", action="store_true",
                                help="Use the original Shop Agent recording configuration (default)")
    trial.add_argument("--approval-wait-seconds", type=int,
                       help=f"Time to wait for the Zoom host, up to {MAX_HOST_APPROVAL_WAIT_SECONDS} seconds")
    trial.add_argument("--zoom-credentials", type=Path, default=DEFAULT_CREDENTIALS)
    recovery = trial.add_mutually_exclusive_group()
    recovery.add_argument("--recover-limited-recording", metavar="HOST_ENDED_AT",
                          help="Send a trial excerpt after independently verifying the host ended the meeting")
    recovery.add_argument("--reissue-incomplete-notes", type=int, nargs="?", const=1, metavar="NOTE_REVISION",
                          help="Reprocess the identified flagged note from the completed trial's final transcript")
    auth = commands.add_parser("zoom-authorize", help="Obtain the organizer's one-time Zoom recording authorization")
    auth.add_argument("--redirect-uri", required=True, help="The registered redirect URL of the internal Zoom app")
    auth.add_argument("--port", type=int, default=8767, help="Loopback OAuth callback port")
    auth.add_argument("--zoom-credentials", type=Path, default=DEFAULT_CREDENTIALS)
    args = parser.parse_args()

    if args.command == "workspace-dry-run":
        args.state_dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix="run-", dir=args.state_dir)).resolve()
        transcript = replay_workspace(path)
        (path / "private-chat.md").write_text(transcript, encoding="utf-8")
        print(transcript)
        print(f"本机验收通过。Docs、Sheets、PDF 各读取两版。\n回放记录 {path}")
        return

    if args.command == "project-dry-run":
        args.state_dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix="run-", dir=args.state_dir)).resolve()
        replies = replay_project(path)
        transcript = "# Atlas 支付灰度｜B 第一批模拟私聊\n\n" + "\n\n".join(
            f"### {message['speaker']}\n\n{message['text']}" for message in replies
        )
        (path / "private-chat.md").write_text(transcript + "\n", encoding="utf-8")
        print(transcript)
        print(f"\n本机验收通过。两场模拟会议、三条备注，费用 0。\n回放记录 {path}")
        return

    if args.command == "thread-dry-run":
        args.state_dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix="run-", dir=args.state_dir)).resolve()
        replies = replay_threads(path)
        transcript = "# Atlas｜SeaTalk 指定线程模拟验收\n\n" + "\n\n".join(
            f"### {speaker}\n\n{message}" for speaker, message in replies
        )
        (path / "private-chat.md").write_text(transcript + "\n", encoding="utf-8")
        print(f"本机验收通过。已验证线程绑定、增量同步、去重和原文回查。\n回放记录 {path / 'private-chat.md'}")
        return

    if args.command == "zoom-authorize":
        try:
            authorize_for_local_use(ZoomOAuth.from_env(args.zoom_credentials), args.redirect_uri, args.port)
        except (ValueError, ZoomError) as error:
            parser.error(str(error))
        return

    if args.command == "dry-run":
        args.state_dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix="run-", dir=args.state_dir)).resolve()
        messages, calls, total = replay(path)
        for message in messages:
            print(f"\n[{message['chat']}] {message['text']}")
        print("\n模拟回放通过。两场会议共交付一份正式稿和一份待复核稿。")
        print(f"模拟模型阶段 {calls} 次，费用 {total}。")
        print(f"本机回放记录 {path}")
        return

    if args.command == "trial":
        shop_mode = not (args.automatic_recording or args.request_recording_permission)
        bounded_host_trial = not args.automatic_recording
        capture_limit = HOST_APPROVAL_CAPTURE_SECONDS if args.request_recording_permission else CAPTURE_SECONDS
        default_duration = HOST_APPROVAL_CAPTURE_SECONDS if bounded_host_trial else CAPTURE_SECONDS
        duration = default_duration if args.recording_limit_seconds is None else args.recording_limit_seconds
        if not 1 <= duration <= capture_limit:
            parser.error(f"recording limit must be between 1 and {capture_limit} seconds")
        if args.approval_wait_seconds is not None:
            if not bounded_host_trial:
                parser.error("--approval-wait-seconds requires a host-controlled recording mode")
            if not 1 <= args.approval_wait_seconds <= MAX_HOST_APPROVAL_WAIT_SECONDS:
                parser.error(f"approval wait must be between 1 and {MAX_HOST_APPROVAL_WAIT_SECONDS} seconds")
        executable = shutil.which("codex")
        if not executable:
            parser.error("the signed-in company Codex CLI is required")
        try:
            recording_oauth = ZoomOAuth.from_env(args.zoom_credentials) if args.automatic_recording else None
            reader = (WorkspaceReader(os.environ.get("MTGBUDDY_GOOGLE_ACCESS_TOKEN", ""))
                      if args.workspace_materials else None)
            if args.configure_app:
                config, key, invitation = receive_local_credentials(args.configure_app, trial=True)
            else:
                config = SeaTalkConfig.from_env()
                key = os.environ.get("RECALL_API_KEY", "")
                invitation = os.environ.get("MTGBUDDY_ZOOM_URL", "")
            args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if args.state_dir.stat().st_mode & 0o077:
                raise ValueError("trial state directory must be private (mode 0700)")
            if args.state_dir.resolve() == args.seatalk_state_dir.resolve():
                raise ValueError("trial state and SeaTalk intake must use separate directories")
            approval_wait = args.approval_wait_seconds or HOST_APPROVAL_WAIT_SECONDS
            recall = RecallClient(key, recording_limit_seconds=duration, approval_wait_seconds=approval_wait)
            workflow = LiveTrial(args.seatalk_state_dir / "workflow.sqlite3", args.state_dir,
                                 config, invitation, recall, executable, recording_oauth=recording_oauth,
                                 host_approval=args.request_recording_permission,
                                 shop_agent_recording=shop_mode, material_reader=reader,
                                 project_tracking=args.projects)
            if args.recover_limited_recording:
                workflow.recover_limited_recording(args.recover_limited_recording)
                return
            if args.reissue_incomplete_notes is not None:
                workflow.reissue_incomplete_notes(args.reissue_incomplete_notes)
        except (ValueError, RecallError) as error:
            parser.error(str(error))
        handler = SeaTalkHandler
        label = "mtgbuddy one-meeting trial"
    elif args.command == "project-seatalk":
        executable = shutil.which(str(args.codex_executable)) if args.codex_executable else shutil.which("codex")
        if not executable:
            parser.error("the signed-in company Codex CLI is required")
        try:
            if (args.recall_profile or args.team_recall) and args.sample_meetings:
                raise ValueError("use separate state for real Recall and sample meetings")
            if args.team_recall and not (args.websocket and args.app_id):
                raise ValueError("--team-recall requires the configured SeaTalk WebSocket service")
            approval, recall = load_recall_profile(args.recall_profile) if args.recall_profile else (None, None)
            if args.workspace_allow_link and not args.workspace_materials:
                raise ValueError("--workspace-allow-link requires --workspace-materials")
            if (args.thread_read or args.thread_route) and not args.thread_sync:
                raise ValueError("thread reading and callback mapping require --thread-sync")
            if args.state_dir.resolve() == args.seatalk_state_dir.resolve():
                raise ValueError("project state and SeaTalk intake must use separate directories")
            args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if args.state_dir.stat().st_mode & 0o077:
                raise ValueError("project state directory must be private (mode 0700)")
            resources.enter_context(resident_lock(args.state_dir))
            credit = None
            if args.team_recall:
                credit = TeamCredit(args.state_dir)
                recall = RecallClient(recall_key(args.keychain_helper, args.app_id))
            private_users = load_private_users(args.private_users) if args.private_users else ()
            if args.workspace_materials and args.sample_meetings:
                raise ValueError("use a separate directory for the real Workspace pilot")
            links = args.workspace_allow_link
            if links is not None:
                links = [material_link(link, versioned=True)[2] for link in links]
            token = os.environ.get("MTGBUDDY_GOOGLE_ACCESS_TOKEN") if args.workspace_materials else None
            if args.websocket:
                if args.workspace_materials and not token:
                    raise ValueError("Google authorization required for Workspace materials")
                app_id = args.configure_app or args.app_id
                if not app_id or (args.configure_app and args.app_id and args.app_id != app_id):
                    raise ValueError("provide the SeaTalk App ID with --app-id or --configure-app")
                if args.configure_app:
                    if not args.keychain_helper.is_file():
                        raise ValueError("build the native macOS Keychain helper before setup")
                    config = receive_local_credentials(app_id, websocket=True)
                    SeaTalkClient(config)._access_token()
                    keychain_app_secret(args.keychain_helper, app_id, store=config.app_secret)
                else:
                    config = SeaTalkConfig(app_id, "", keychain_app_secret(args.keychain_helper, app_id), "")
            elif args.app_id:
                raise ValueError("--app-id is only used with --websocket")
            elif args.workspace_materials and not token and args.configure_app:
                config, token = receive_local_credentials(args.configure_app, workspace=True)
            else:
                if args.workspace_materials and not token:
                    raise ValueError("Google authorization required. Use the local setup page or MTGBUDDY_GOOGLE_ACCESS_TOKEN")
                config = (receive_local_credentials(args.configure_app) if args.configure_app else SeaTalkConfig.from_env())
            google = None
            if args.workspace_materials:
                google = WorkspaceReader(token, versioned=True, allowed_links=links)
            elif args.sample_materials:
                google = AtlasWorkspace(args.state_dir).reader
            route = None
            if args.thread_route:
                try:
                    route = json.loads(args.thread_route.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raise ValueError("could not read the verified SeaTalk callback route") from None
                if not isinstance(route, dict):
                    raise ValueError("the verified SeaTalk callback route must be an object")
            group_profile = None
            if args.group_profile:
                try:
                    group_profile = json.loads(args.group_profile.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raise ValueError("could not read the approved SeaTalk group profile") from None
                if not isinstance(group_profile, dict):
                    raise ValueError("the approved SeaTalk group profile must be an object")
            workflow = TeamPilot(args.seatalk_state_dir / "workflow.sqlite3", args.state_dir, config,
                                 executable, private_users=private_users, sample_meetings=args.sample_meetings,
                                 workspace_reader=google, pdf_uploads=args.pdf_uploads, thread_link=args.thread_sync,
                                 thread_read=args.thread_read, thread_route=route,
                                 multi_thread=args.multi_thread, group_profile=group_profile,
                                 recall=recall, recall_approval=approval, team_credit=credit,
                                 private_intent=args.private_intent, private_tasks=args.private_tasks)
        except (OSError, ValueError, sqlite3.Error, SeaTalkError) as error:
            parser.error(str(error))
        if args.websocket:
            try:
                serve_socket(workflow)
            except KeyboardInterrupt:
                pass
            except (ConnectionRejected, RuntimeError, ValueError) as error:
                parser.error(str(error))
            return
        handler = SeaTalkHandler
        label = "Aparecium project pilot"
    elif args.command == "seatalk":
        try:
            config = (
                receive_local_credentials(args.configure_app)
                if args.configure_app else SeaTalkConfig.from_env()
            )
        except ValueError as error:
            parser.error(str(error))
        workflow = SeaTalkSmoke(args.state_dir / "workflow.sqlite3", config)
        if workflow.pairing_code:
            print(f"首次本人绑定 /mtgbuddy ping {workflow.pairing_code}", flush=True)
        handler = SeaTalkHandler
        label = "mtgbuddy SeaTalk live"
    else:
        workflow = workflow_for(args.state_dir, automatic_notes=args.automatic_notes, projects=args.projects)
        handler = Handler
        label = "mtgbuddy dry-run"
    try:
        with running_server(workflow, port=args.port, handler=handler) as port:
            print(f"{label} listening on http://127.0.0.1:{port}", flush=True)
            threading.Event().wait()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
