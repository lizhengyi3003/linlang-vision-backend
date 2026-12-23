"""FR-09/10/11/12/13 合规管理端服务：用户管控、聊天审计、大模型配置、标注导出、模型版本与系统配置。"""
from __future__ import annotations

import io
import json
import math
import os
import tempfile
import warnings
import zipfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from PIL import Image
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError

from app.config import AppSettings, DEFAULT_SYSTEM_PROMPT
from app.models.database import DatabaseManager
from app.models.entities import (
    AnnotationSample,
    AuditLog,
    LlmConfig,
    ModelVersion,
    OfficeMessage,
    ScreeningItem,
    ScreeningTask,
    SystemConfig,
    User,
    now_ts,
)
from app.services.office_service import OfficeService
from app.services.account_compat_service import _authorize, _ensure_admin_remains, _write
from app.services.presence_service import PresenceHub
from app.services.security_service import AuthUser, SecurityService
from app.services.vision_service import VisionService

VALID_ROLES = {"admin", "officer"}


class AdminService:
    def __init__(
        self,
        settings: AppSettings,
        db: DatabaseManager,
        security: SecurityService,
        presence: PresenceHub,
        office: OfficeService,
        vision: VisionService,
    ) -> None:
        self.settings = settings
        self.db = db
        self.security = security
        self.presence = presence
        self.office = office
        self.vision = vision

    # --- FR-10 用户管理 ---
    @staticmethod
    def _serialize_user(user: User, current_admin_id: int) -> dict[str, Any]:
        return {
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "role_label": "管理员" if user.role == "admin" else "普通关员",
            "enabled": user.enabled,
            "status_label": "启用" if user.enabled else "禁用",
            "created_at": user.created_at,
            "is_current": user.id == current_admin_id,
        }

    def list_users(
        self,
        actor: AuthUser,
        *,
        keyword: str = "",
        role: str = "",
        status: str = "",
    ) -> list[dict[str, Any]]:
        with self.db.read_session() as db:
            stmt = select(User).order_by(User.id.asc())
            kw = keyword.strip()
            if kw:
                stmt = stmt.where(User.username.contains(kw))
            if role in VALID_ROLES:
                stmt = stmt.where(User.role == role)
            if status == "enabled":
                stmt = stmt.where(User.enabled == True)  # noqa: E712
            elif status == "disabled":
                stmt = stmt.where(User.enabled == False)  # noqa: E712
            rows = db.scalars(stmt).all()
        return [self._serialize_user(u, actor.id) for u in rows]

    def create_user(self, actor: AuthUser, *, username: str, role: str, password: str) -> dict[str, Any]:
        uname = username.strip()
        if not uname:
            raise ValueError("用户名不能为空")
        if role not in VALID_ROLES:
            raise ValueError("角色仅支持管理员或普通关员")
        if not password or len(password) < 6:
            raise ValueError("初始密码不能为空且不少于 6 位")
        password_hash = self.security.hash_password(password)
        try:
            with _write(self.db) as db:
                current = _authorize(db, actor)
                row = User(
                    username=uname,
                    password_hash=password_hash,
                    role=role,
                    enabled=True,
                )
                db.add(row)
                db.flush()
                self.db.record_audit(
                    db,
                    actor_id=current.id,
                    actor_name=current.username,
                    action="account.create",
                    target=uname,
                    detail={"role": role},
                )
                out = self._serialize_user(row, current.id)
        except IntegrityError as exc:
            raise ValueError("用户名已存在，请使用其他用户名") from exc
        self.presence.broadcast_metrics()
        return out

    def reset_password(self, actor: AuthUser, target_user_id: int, new_password: str) -> dict[str, Any]:
        if not new_password or len(new_password) < 6:
            raise ValueError("新密码不能为空且不少于 6 位")
        password_hash = self.security.hash_password(new_password)
        with _write(self.db) as db:
            current = _authorize(db, actor)
            if target_user_id == current.id:
                raise ValueError("当前登录账号不可在此重置密码")
            row = db.get(User, target_user_id)
            if row is None:
                raise ValueError("账号不存在")
            row.password_hash = password_hash
            row.updated_at = now_ts()
            self.security.revoke_all_user_sessions(db, row.id)
            self.db.record_audit(
                db,
                actor_id=current.id,
                actor_name=current.username,
                action="account.reset_password",
                target=row.username,
            )
            out = self._serialize_user(row, current.id)
        self.presence.force_disconnect_user(target_user_id, reason="账号密码已更新，请重新登录")
        return out

    def set_user_enabled(self, actor: AuthUser, target_user_id: int, enabled: bool) -> dict[str, Any]:
        with _write(self.db) as db:
            current = _authorize(db, actor)
            if target_user_id == current.id and not enabled:
                raise ValueError("当前登录的管理员账号不可被禁用或强制下线")
            row = db.get(User, target_user_id)
            if row is None:
                raise ValueError("账号不存在")
            _ensure_admin_remains(db, row, role=row.role, enabled=enabled)
            revoke_sessions = row.enabled != enabled or not enabled
            row.enabled = bool(enabled)
            row.updated_at = now_ts()
            if revoke_sessions:
                self.security.revoke_all_user_sessions(db, row.id)
            self.db.record_audit(
                db,
                actor_id=current.id,
                actor_name=current.username,
                action="account.enable" if enabled else "account.disable",
                target=row.username,
            )
            out = self._serialize_user(row, current.id)

        if revoke_sessions:
            self.presence.force_disconnect_user(target_user_id, reason="账号状态已更新，请重新登录")
        else:
            self.presence.broadcast_metrics()
        return out

    # --- FR-11 聊天审计（只读、查询留痕） ---
    def query_chat_audit(
        self,
        actor: AuthUser,
        *,
        start_ts: float | None = None,
        end_ts: float | None = None,
        sender: str = "",
        msg_type: str = "",
        keyword: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with self.db.session() as db:
            stmt = select(OfficeMessage).order_by(desc(OfficeMessage.created_at))
            if start_ts is not None:
                stmt = stmt.where(OfficeMessage.created_at >= start_ts)
            if end_ts is not None:
                stmt = stmt.where(OfficeMessage.created_at <= end_ts)
            s_kw = sender.strip()
            if s_kw:
                stmt = stmt.where(OfficeMessage.sender_name.contains(s_kw))
            if msg_type in {"text", "image", "emoji", "alert", "system"}:
                stmt = stmt.where(OfficeMessage.msg_type == msg_type)
            kw = keyword.strip()
            if kw:
                # FR-11 规则 1-2：关键词作用于文本及告警文字说明，系统提示不要求参与关键词匹配
                stmt = stmt.where(
                    OfficeMessage.msg_type.in_(("text", "alert", "emoji", "image")),
                    OfficeMessage.content.contains(kw),
                )
            rows = db.scalars(stmt.limit(limit)).all()
            self.db.record_audit(
                db,
                actor_id=actor.id,
                actor_name=actor.username,
                action="chat_audit.query",
                target="office_messages",
                detail={
                    "sender": s_kw,
                    "msg_type": msg_type,
                    "keyword": kw,
                    "start_ts": start_ts,
                    "end_ts": end_ts,
                    "result_count": len(rows),
                },
            )
        return [self.office.serialize_message(r) for r in rows]

    # --- FR-12 大模型配置 ---
    def get_llm_config(self) -> dict[str, Any]:
        with self.db.read_session() as db:
            cfg = db.get(LlmConfig, 1)
            if cfg is None:
                return {
                    "api_base": "",
                    "api_key_masked": "",
                    "has_api_key": False,
                    "model_name": "",
                    "system_prompt": DEFAULT_SYSTEM_PROMPT,
                    "updated_at": None,
                    "updated_by": "",
                }
            plain_key = self.security.decrypt_secret(cfg.api_key_encrypted)
            return {
                "api_base": cfg.api_base,
                "api_key_masked": self.security.mask_secret(plain_key),
                "has_api_key": bool(plain_key),
                "model_name": cfg.model_name,
                "system_prompt": cfg.system_prompt or DEFAULT_SYSTEM_PROMPT,
                "updated_at": cfg.updated_at,
                "updated_by": cfg.updated_by,
            }

    def save_llm_config(
        self,
        actor: AuthUser,
        *,
        api_base: str,
        api_key: str,
        model_name: str,
        system_prompt: str,
    ) -> dict[str, Any]:
        base_clean = api_base.strip()
        model_clean = model_name.strip()
        key_clean = api_key.strip()
        prompt_clean = system_prompt.strip() or DEFAULT_SYSTEM_PROMPT
        if not base_clean:
            raise ValueError("大模型服务地址（api_base）不能为空")
        if not model_clean:
            raise ValueError("模型名称（model_name）不能为空")

        with self.db.session() as db:
            cfg = db.get(LlmConfig, 1)
            if cfg is None:
                if not key_clean:
                    raise ValueError("首次配置必须填写 API Key")
                cfg = LlmConfig(id=1)
                db.add(cfg)
            else:
                if not key_clean and not cfg.api_key_encrypted:
                    raise ValueError("首次配置必须填写 API Key")

            cfg.api_base = base_clean
            cfg.model_name = model_clean
            cfg.system_prompt = prompt_clean
            if key_clean:
                cfg.api_key_encrypted = self.security.encrypt_secret(key_clean)
            cfg.updated_at = now_ts()
            cfg.updated_by = actor.username

            # FR-12 规则 5：留痕中严禁记录明文密钥
            self.db.record_audit(
                db,
                actor_id=actor.id,
                actor_name=actor.username,
                action="llm_config.save",
                target=model_clean,
                detail={
                    "api_base": base_clean,
                    "model_name": model_clean,
                    "key_updated": bool(key_clean),
                },
            )
        return self.get_llm_config()

    # --- FR-13 数据标注与模型版本 ---
    def list_annotations(self) -> list[dict[str, Any]]:
        with self.db.read_session() as db:
            rows = db.execute(
                select(AnnotationSample, ScreeningItem, ScreeningTask)
                .join(ScreeningItem, AnnotationSample.screening_item_id == ScreeningItem.id)
                .join(ScreeningTask, ScreeningItem.task_id == ScreeningTask.id)
                .order_by(desc(AnnotationSample.created_at))
            ).all()
        out = []
        for sample, item, task in rows:
            out.append({
                "id": sample.id,
                "screening_item_id": sample.screening_item_id,
                "label": sample.label,
                "label_display": "嫌疑人（周sir）" if sample.label == "周sir" else "确认误报",
                "bbox": json.loads(sample.bbox_json or "[]"),
                "notes": sample.notes,
                "annotator_name": sample.annotator_name,
                "exported": sample.exported,
                "created_at": sample.created_at,
                "source_label": task.source_label,
                "item_label": item.item_label,
                "capture_url": f"/api/files/{item.capture_path}" if item.capture_path else "",
                "annotated_url": f"/api/files/{item.annotated_path}" if item.annotated_path else "",
            })
        return out

    def create_annotation(
        self,
        actor: AuthUser,
        *,
        screening_item_id: str,
        label: str,
        bbox: list[list[float]] | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        if label not in ("周sir", "false_positive"):
            raise ValueError("标注类别仅支持「周sir」或「false_positive（误报）」")
        with self.db.session() as db:
            item = db.get(ScreeningItem, screening_item_id)
            if item is None:
                raise ValueError("筛查抓拍记录不存在")
            if bbox is None and label == "周sir":
                dets = json.loads(item.detections_json or "[]")
                bbox_val = [d["bbox"] for d in dets if "bbox" in d]
            else:
                bbox_val = bbox or []
            sample = AnnotationSample(
                screening_item_id=item.id,
                label=label,
                bbox_json=json.dumps(bbox_val, ensure_ascii=False),
                notes=notes.strip(),
                annotator_id=actor.id,
                annotator_name=actor.username,
            )
            db.add(sample)
            db.flush()
            self.db.record_audit(
                db,
                actor_id=actor.id,
                actor_name=actor.username,
                action="annotation.create",
                target=sample.id,
                detail={"screening_item_id": item.id, "label": label},
            )
            return {
                "id": sample.id,
                "screening_item_id": sample.screening_item_id,
                "label": sample.label,
                "bbox": bbox_val,
                "notes": sample.notes,
                "exported": sample.exported,
                "created_at": sample.created_at,
            }

    def export_training_dataset(self, actor: AuthUser) -> tuple[Path, int]:
        """FR-13：导出 YOLO 训练集 ZIP；若无样本拒绝导出，绝不生成空训练集冒充成功。"""
        try:
            self.settings.exports_dir.mkdir(parents=True, exist_ok=True)
            data_root = Path(self.settings.data_dir).resolve(strict=True)
        except (OSError, RuntimeError):
            raise ValueError("训练数据或导出目录不可用") from None
        temporary_zip: Path | None = None
        published_zip: Path | None = None

        def read_original_capture(item: ScreeningItem) -> tuple[bytes, int, int, str]:
            relative = Path(item.capture_path or "")
            if (not item.capture_path or relative.is_absolute()
                    or any(part in ("", ".", "..") for part in relative.parts)):
                raise ValueError("原始抓拍路径无效")
            candidate = data_root.joinpath(relative)
            current = data_root
            for part in relative.parts:
                current = current / part
                if current.is_symlink():
                    raise ValueError("原始抓拍不可用")
            try:
                source = candidate.resolve(strict=True)
                try:
                    source.relative_to(data_root)
                except ValueError:
                    raise ValueError("原始抓拍路径越界") from None
                if not source.is_file():
                    raise ValueError("原始抓拍不是普通文件")
                raw = source.read_bytes()
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError("原始抓拍缺失或不可读取") from exc

            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", Image.DecompressionBombWarning)
                    with Image.open(io.BytesIO(raw)) as image:
                        image_format = (image.format or "").upper()
                        image.verify()
                    with Image.open(io.BytesIO(raw)) as image:
                        image.load()
                        width, height = image.size
            except Exception as exc:
                raise ValueError("原始抓拍损坏或无法解码") from exc
            if image_format not in {"JPEG", "PNG"} or width <= 0 or height <= 0:
                raise ValueError("原始抓拍格式或尺寸无效")
            return raw, width, height, "jpg" if image_format == "JPEG" else "png"

        def label_text(sample: AnnotationSample, width: int, height: int) -> str:
            if sample.label == "false_positive":
                return ""
            if sample.label != self.settings.target_label:
                raise ValueError("标注类别无效")
            try:
                boxes = json.loads(sample.bbox_json or "[]")
            except (TypeError, ValueError) as exc:
                raise ValueError("正样本框数据无法解析") from exc
            if not isinstance(boxes, list) or not boxes:
                raise ValueError("正样本至少需要一个有效框")

            lines: list[str] = []
            for box in boxes:
                if not isinstance(box, (list, tuple)) or len(box) != 4:
                    raise ValueError("正样本框格式无效")
                if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in box):
                    raise ValueError("正样本框坐标无效")
                try:
                    x1, y1, x2, y2 = (float(value) for value in box)
                except (OverflowError, ValueError):
                    raise ValueError("正样本框坐标无效") from None
                if not all(math.isfinite(value) for value in (x1, y1, x2, y2)):
                    raise ValueError("正样本框坐标非有限数")
                if x1 < 0 or y1 < 0 or x2 > width or y2 > height or x2 <= x1 or y2 <= y1:
                    raise ValueError("正样本框越界或面积为零")

                center_x = ((x1 + x2) / 2.0) / width
                center_y = ((y1 + y2) / 2.0) / height
                box_width = (x2 - x1) / width
                box_height = (y2 - y1) / height
                normalized = (center_x, center_y, box_width, box_height)
                if (not all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in normalized)
                        or box_width <= 0.0 or box_height <= 0.0):
                    raise ValueError("正样本框归一化无效")
                serialized = [f"{value:.10f}" for value in normalized]
                if any(not math.isfinite(float(value)) for value in serialized):
                    raise ValueError("正样本框序列化失败")
                if float(serialized[2]) <= 0.0 or float(serialized[3]) <= 0.0:
                    raise ValueError("正样本框归一化面积过小")
                lines.append("0 " + " ".join(serialized))
            return "\n".join(lines) + "\n"

        try:
            with self.db.session() as db:
                rows = db.execute(
                    select(AnnotationSample, ScreeningItem)
                    .join(ScreeningItem, AnnotationSample.screening_item_id == ScreeningItem.id)
                    .order_by(AnnotationSample.created_at.asc())
                ).all()
                if not rows:
                    raise ValueError("当前尚无已标注样本，无法导出训练集")

                prepared: list[tuple[AnnotationSample, ScreeningItem, str, str, str]] = []
                for index, (sample, item) in enumerate(rows, start=1):
                    try:
                        _, width, height, extension = read_original_capture(item)
                        labels = label_text(sample, width, height)
                    except ValueError as exc:
                        raise ValueError(f"标注样本 {sample.id} 导出失败（{exc}）") from None
                    stem = f"sample_{index:04d}_{sample.id[:6]}"
                    prepared.append((sample, item, stem, extension, labels))

                zip_name = f"yolo_dataset_{int(now_ts())}_{uuid4().hex[:12]}.zip"
                zip_path = self.settings.exports_dir / zip_name
                if zip_path.exists():
                    raise ValueError("训练集导出文件名冲突，请重试")
                try:
                    descriptor, temp_name = tempfile.mkstemp(
                        prefix=f".{zip_name}.", suffix=".tmp", dir=self.settings.exports_dir,
                    )
                except OSError:
                    raise ValueError("无法创建训练集临时文件") from None
                temporary_zip = Path(temp_name)
                try:
                    os.close(descriptor)
                except OSError:
                    raise ValueError("无法准备训练集临时文件") from None

                manifest = []
                try:
                    with zipfile.ZipFile(temporary_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                        archive.writestr("classes.txt", f"{self.settings.target_label}\n")
                        archive.writestr(
                            "data.yaml",
                            "# This export contains training samples only. Supply independent validation samples under images/val before training.\n"
                            f"path: .\ntrain: images/train\nval: images/val\nnames:\n  0: {self.settings.target_label}\n",
                        )
                        archive.writestr("images/val/", "")
                        archive.writestr("labels/val/", "")
                        for sample, item, stem, extension, expected_labels in prepared:
                            try:
                                raw, width, height, actual_extension = read_original_capture(item)
                                actual_labels = label_text(sample, width, height)
                                if (actual_extension != extension or actual_labels != expected_labels):
                                    raise ValueError("原始抓拍或标注在导出期间发生变化")
                            except ValueError as exc:
                                raise ValueError(f"标注样本 {sample.id} 导出失败（{exc}）") from None
                            try:
                                archive.writestr(f"images/train/{stem}.{extension}", raw)
                                archive.writestr(f"labels/train/{stem}.txt", expected_labels)
                            except Exception:
                                raise ValueError(f"标注样本 {sample.id} 导出失败（压缩写入失败）") from None
                            manifest.append({
                                "sample_id": sample.id,
                                "screening_item_id": item.id,
                                "stem": stem,
                                "label": sample.label,
                                "annotator": sample.annotator_name,
                            })
                        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                except ValueError:
                    raise
                except Exception:
                    raise ValueError("训练集压缩失败，未完成导出") from None

                try:
                    os.replace(temporary_zip, zip_path)
                except OSError:
                    raise ValueError("训练集文件发布失败，未完成导出") from None
                temporary_zip = None
                published_zip = zip_path
                for sample, _item, _stem, _extension, _labels in prepared:
                    sample.exported = True
                self.db.record_audit(
                    db,
                    actor_id=actor.id,
                    actor_name=actor.username,
                    action="annotation.export",
                    target=zip_name,
                    detail={"sample_count": len(rows)},
                )
            return zip_path, len(rows)
        except BaseException as exc:
            cleanup_failed = False
            for unfinished in (temporary_zip, published_zip):
                if unfinished is not None:
                    try:
                        unfinished.unlink(missing_ok=True)
                    except OSError:
                        cleanup_failed = True
            if cleanup_failed:
                raise RuntimeError("导出失败，且未完成文件清理失败") from exc
            if isinstance(exc, (ValueError, OSError)):
                message = str(exc)
                if message.startswith("当前尚无已标注样本") or message.startswith("标注样本 "):
                    if isinstance(exc, ValueError):
                        raise
                raise ValueError("训练集导出失败，未完成导出") from None
            raise

    def list_model_versions(self) -> list[dict[str, Any]]:
        with self.db.read_session() as db:
            rows = db.scalars(select(ModelVersion).order_by(ModelVersion.tier.asc(), ModelVersion.created_at.desc())).all()
        bindings = self.vision.active_model_bindings(rows)
        out = []
        for r in rows:
            active_modes = [mode for mode, version in bindings.items() if version.id == r.id]
            out.append({
                "id": r.id,
                "tier": r.tier,
                "version_name": r.version_name,
                "file_path": r.file_path,
                "file_exists": self.vision.model_file_available(r.file_path),
                "active_modes": active_modes,
                "is_active": bool(active_modes),
                "notes": r.notes,
                "created_at": r.created_at,
            })
        return out

    def register_model_version(
        self,
        actor: AuthUser,
        *,
        tier: str,
        version_name: str,
        file_path: str = "",
        upload_bytes: bytes | None = None,
        upload_filename: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        if tier not in ("YOLO11n", "YOLO11l"):
            raise ValueError("权重档位仅支持 YOLO11n 或 YOLO11l")
        vname = version_name.strip()
        if not vname:
            raise ValueError("版本标识不能为空")

        if upload_bytes is not None:
            if not upload_bytes:
                raise ValueError("上传的权重文件为空")
            safe = os.path.basename(upload_filename or f"{tier}_{uuid4().hex[:6]}.pt")
            target_path = self.settings.weights_dir / f"{uuid4().hex[:8]}_{safe}"
            target_path.write_bytes(upload_bytes)
            resolved_path = str(target_path)
        else:
            p = Path(file_path.strip())
            if not p.is_absolute():
                p = (self.settings.data_dir.parent / p).resolve()
            resolved_path = str(p)

        with self.db.session() as db:
            row = ModelVersion(
                tier=tier,
                version_name=vname,
                file_path=resolved_path,
                active_modes="",
                is_active=False,
                notes=notes.strip(),
            )
            db.add(row)
            db.flush()
            self.db.record_audit(
                db,
                actor_id=actor.id,
                actor_name=actor.username,
                action="model_version.register",
                target=vname,
                detail={"tier": tier, "file_path": resolved_path},
            )
            p_check = Path(resolved_path)
            return {
                "id": row.id,
                "tier": row.tier,
                "version_name": row.version_name,
                "file_path": row.file_path,
                "file_exists": p_check.is_file() and p_check.stat().st_size > 0,
                "active_modes": [],
                "is_active": False,
                "notes": row.notes,
                "created_at": row.created_at,
            }

    def activate_model_version(
        self,
        actor: AuthUser,
        version_id: str,
        *,
        modes: list[str] | None = None,
    ) -> dict[str, Any]:
        """FR-13：切换生效权重；指定文件不可用时拒绝切换并保持原权重。"""
        with self.db.session() as db:
            # Read/modify every affected binding under one SQLite writer transaction.
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            target = db.get(ModelVersion, version_id)
            if target is None:
                raise ValueError("模型版本不存在")
            assigned_modes = self.vision.validate_mode_assignment(target.tier, modes)
            self.vision.prepare_model_version(target)

            # A partial activation transfers only selected modes, preserving each other owner.
            others = db.scalars(select(ModelVersion).where(
                ModelVersion.id != target.id, ModelVersion.tier == target.tier,
            )).all()
            for other in others:
                cur_modes = self.vision.declared_model_modes(other)
                remaining = [m for m in cur_modes if m not in assigned_modes]
                if remaining != cur_modes:
                    other.active_modes = ",".join(remaining)
                    other.is_active = bool(remaining)

            target_modes = set(self.vision.declared_model_modes(target)) | set(assigned_modes)
            target.active_modes = ",".join(mode for mode in self.vision.modes_for_tier(target.tier) if mode in target_modes)
            target.is_active = True

            self.db.record_audit(
                db,
                actor_id=actor.id,
                actor_name=actor.username,
                action="model_version.activate",
                target=target.version_name,
                detail={"tier": target.tier, "modes": assigned_modes},
            )

        # Existing tasks retain their selected model info and cached instance.
        return self.vision.model_status_summary()

    # --- 系统名称与图标动态配置 ---
    def get_system_config(self) -> dict[str, Any]:
        with self.db.read_session() as db:
            cfg = db.get(SystemConfig, 1)
            if cfg is None:
                return {
                    "system_name": "海关缉私嫌疑人筛查综合系统",
                    "workbench_footer": "海关缉私嫌疑人筛查综合系统",
                    "admin_footer": "合规管控",
                    "icon_url": "",
                }
            icon_url = f"/api/files/{cfg.icon_path}" if cfg.icon_path and (self.settings.data_dir / cfg.icon_path).is_file() else ""
            return {
                "system_name": cfg.system_name,
                "workbench_footer": cfg.workbench_footer,
                "admin_footer": cfg.admin_footer,
                "icon_url": icon_url,
                "updated_at": cfg.updated_at,
                "updated_by": cfg.updated_by,
            }

    def update_system_config(
        self,
        actor: AuthUser,
        *,
        system_name: str,
        workbench_footer: str = "",
        admin_footer: str = "",
        icon_bytes: bytes | None = None,
        icon_filename: str = "",
    ) -> dict[str, Any]:
        name_clean = system_name.strip()
        if not name_clean:
            raise ValueError("系统名称不能为空")
        icon_rel = None
        if icon_bytes is not None and len(icon_bytes) > 0:
            VisionService.decode_image_bytes(icon_bytes)
            ext = Path(os.path.basename(icon_filename or "icon.png")).suffix.lower()
            if ext not in (".png", ".jpg", ".jpeg", ".webp", ".ico"):
                ext = ".png"
            dest = self.settings.uploads_dir / f"sys_icon_{uuid4().hex[:8]}{ext}"
            dest.write_bytes(icon_bytes)
            icon_rel = str(dest.relative_to(self.settings.data_dir)).replace("\\", "/")

        with self.db.session() as db:
            cfg = db.get(SystemConfig, 1)
            if cfg is None:
                cfg = SystemConfig(id=1)
                db.add(cfg)
            cfg.system_name = name_clean
            if workbench_footer.strip():
                cfg.workbench_footer = workbench_footer.strip()
            if admin_footer.strip():
                cfg.admin_footer = admin_footer.strip()
            if icon_rel is not None:
                cfg.icon_path = icon_rel
            cfg.updated_at = now_ts()
            cfg.updated_by = actor.username
            self.db.record_audit(
                db,
                actor_id=actor.id,
                actor_name=actor.username,
                action="system_config.update",
                target=name_clean,
            )
        return self.get_system_config()

    def list_audit_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.read_session() as db:
            rows = db.scalars(select(AuditLog).order_by(desc(AuditLog.created_at)).limit(limit)).all()
        return [
            {
                "id": r.id,
                "actor_name": r.actor_name,
                "action": r.action,
                "target": r.target,
                "detail": json.loads(r.detail_json or "{}"),
                "created_at": r.created_at,
            }
            for r in rows
        ]
