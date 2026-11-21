import argparse
from pathlib import Path
import sys

from app.core.config import MODEL_PROTOCOLS, MODEL_REASONING_EFFORTS, ConfigurationError, load_cli_settings
from app.execution.backend import UnavailableBackend
from app.execution.docker import DockerBackend
from app.harness.persistence import PersistenceError, SQLiteStore
from app.web.server import create_server
from app.web.tasks import TaskManager


def build_parser():
    parser = argparse.ArgumentParser(prog="codeatlas-web", description="CodeAtlas 本地Web控制台")
    parser.add_argument("--workspace", help="目标工作区，默认当前目录")
    parser.add_argument("--config", help="与CLI共用的TOML配置文件")
    parser.add_argument("--state-dir", help="工作区外的持久化状态目录")
    parser.add_argument("--port", type=int, default=8765, help="本机HTTP端口，默认8765")
    parser.add_argument("--static-dir", help="已构建的console/dist目录")
    parser.add_argument("--dev-origin", help="明确允许的Vite本机开发来源")
    parser.add_argument("--sandbox-image-id", help="可信本地Docker镜像完整ID")
    parser.add_argument("--docker-executable", help="工作区外的可信Docker启动器绝对路径")
    parser.add_argument("--model-endpoint", help="模型端点，仅在页面选择真实模型模式后请求")
    parser.add_argument("--model-protocol", choices=sorted(MODEL_PROTOCOLS), help="模型 API 协议，默认 openai_chat")
    parser.add_argument("--model-name", help="模型名称")
    parser.add_argument("--model-reasoning-effort", choices=sorted(MODEL_REASONING_EFFORTS), help="可选模型推理强度，省略时使用服务端默认值")
    return parser


def default_static_directory():
    bundled = Path(__file__).resolve().with_name("static")
    if (bundled / "index.html").is_file():
        return bundled
    source_build = Path(__file__).resolve().parents[2] / "console" / "dist"
    return source_build if (source_build / "index.html").is_file() else None


def main(argv=None):
    arguments = build_parser().parse_args(argv)
    overrides = {name: getattr(arguments, name) for name in ("workspace", "state_dir", "sandbox_image_id", "docker_executable", "model_endpoint", "model_protocol", "model_name", "model_reasoning_effort") if getattr(arguments, name) is not None}
    overrides["persist"] = True
    manager = None
    server = None
    store = None
    try:
        settings = load_cli_settings(overrides, config_path=arguments.config)
        static_directory = Path(arguments.static_dir).resolve() if arguments.static_dir else default_static_directory()
        backend = DockerBackend(settings.sandbox_image_id, executable=settings.docker_executable) if settings.sandbox_image_id else UnavailableBackend()
        store = SQLiteStore(settings.state_dir or settings.default_state_dir, workspace=settings.workspace)
        manager = TaskManager(settings.workspace, store=store, config=settings.config, backend=backend)
        server = create_server(manager, port=arguments.port, static_directory=static_directory, dev_origin=arguments.dev_origin)
        print(f"CodeAtlas Web: http://127.0.0.1:{server.server_address[1]}", flush=True)
        print("按 Ctrl+C 停止；真实模型请求需要在页面中显式选择。", file=sys.stderr, flush=True)
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        return 0
    except (ConfigurationError, PersistenceError, ValueError, OSError):
        print("CodeAtlas Web 未启动：请检查本机端口、工作区、配置及工作区外的状态目录。", file=sys.stderr)
        return 2
    finally:
        try:
            if server is not None:
                server.server_close()
        finally:
            try:
                if manager is not None:
                    manager.close()
            finally:
                if store is not None:
                    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
