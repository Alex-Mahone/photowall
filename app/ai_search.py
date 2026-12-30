# -*- coding: utf-8 -*-
"""PhotoWall 本地 AI 搜索：OCR + SigLIP2 语义向量 + 人脸检测聚类。

所有推理都在本机完成；模型和索引存放在 PhotoWall 的数据目录。
该模块只依赖标准库到导入阶段，onnxruntime / rapidocr / tokenizers / PIL
都在模型真正加载时才导入，避免拖慢没有启用 AI 搜索时的启动速度。
"""
from __future__ import annotations

import json
import os
import pickle
import re
import sqlite3
import threading
import time
import traceback
import urllib.request
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor

# 模型文件清单：优先国内镜像，失败再回退官方站点。
_HF_MIRROR = "https://hf-mirror.com"
_HF_OFFICIAL = "https://huggingface.co"
_MODEL_MANIFEST = [
    {
        "rel": "siglip2/vision_model.onnx",
        "urls": [
            _HF_MIRROR + "/onnx-community/siglip2-base-patch16-224-ONNX/resolve/main/onnx/vision_model_int8.onnx",
            _HF_OFFICIAL + "/onnx-community/siglip2-base-patch16-224-ONNX/resolve/main/onnx/vision_model_int8.onnx",
        ],
        "size": 94553333,
    },
    {
        "rel": "siglip2/text_model.onnx",
        "urls": [
            _HF_MIRROR + "/onnx-community/siglip2-base-patch16-224-ONNX/resolve/main/onnx/text_model_int8.onnx",
            _HF_OFFICIAL + "/onnx-community/siglip2-base-patch16-224-ONNX/resolve/main/onnx/text_model_int8.onnx",
        ],
        "size": 283438275,
    },
    {
        "rel": "siglip2/tokenizer.json",
        "urls": [
            _HF_MIRROR + "/onnx-community/siglip2-base-patch16-224-ONNX/resolve/main/tokenizer.json",
            _HF_OFFICIAL + "/onnx-community/siglip2-base-patch16-224-ONNX/resolve/main/tokenizer.json",
        ],
        "size": 34363039,
    },
    {
        "rel": "face/detection.onnx",
        "urls": [
            _HF_MIRROR + "/immich-app/buffalo_l/resolve/main/detection/model.onnx",
            _HF_OFFICIAL + "/immich-app/buffalo_l/resolve/main/detection/model.onnx",
        ],
        "size": 16923827,
    },
    {
        "rel": "face/recognition.onnx",
        "urls": [
            _HF_MIRROR + "/immich-app/buffalo_l/resolve/main/recognition/model.onnx",
            _HF_OFFICIAL + "/immich-app/buffalo_l/resolve/main/recognition/model.onnx",
        ],
        "size": 174383860,
    },
]

_AI_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".heic", ".heif", ".tif", ".tiff"}
_BADGE_ORDER = ("文件名", "标签", "信息", "图中文字", "人物", "画面语义")
_SIGLIP_SIZE = 224
_SIGLIP_MAX_LEN = 64
_FACE_MIN_SCORE = 0.65
_FACE_MIN_SIZE = 24.0
_FACE_CLUSTER_SIM = 0.42
_FACE_MERGE_SIM = 0.44
_FACE_LINK_SIM = 0.52
_FACE_PIPELINE_VER = 2
_FACE_SCOPE_VER = 2
_FACE_SKIP_DIRS = ("03_网络素材",)
_SEMANTIC_MIN_COS = 0.072
_SEMANTIC_REL = 0.78
_QUERY_LIMIT_MAX = 200
_INDEX_CHUNK_SLEEP = 0.01
_OCR_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _norm_text(s):
    return re.sub(r"\s+", "", str(s or "").lower())


def _ocr_informative_len(tok):
    """一个 OCR 片段里有多少「像正文」的字符；水印/Logo/编号碎片接近 0。"""
    tok = _norm_text(tok)
    if not tok:
        return 0
    cjk = len(_OCR_CJK_RE.findall(tok))
    alnum = sum(1 for ch in tok if ch.isalnum())
    if cjk >= 2:
        return len(tok)
    if cjk == 1 and len(tok) >= 3:
        return len(tok)
    if alnum >= 4 and cjk >= 1:
        return len(tok)
    if alnum >= 6 and not tok.isdigit():
        return len(tok)
    return 0


def _ocr_match_quality(text, qn):
    """返回 0..1 的 OCR 文本可信度（供排序用，不丢弃原始 ocr_text）。"""
    tn = _norm_text(text)
    total = len(tn)
    if not total:
        return 0.0
    if total >= 12:
        return 1.0
    tokens = [_norm_text(t) for t in re.split(r"\s+", str(text or "").strip()) if t.strip()]
    informative = sum(_ocr_informative_len(t) for t in tokens)
    ratio = min(1.0, informative / max(1, total))
    if qn and any(qn in t and _ocr_informative_len(t) > 0 for t in tokens):
        ratio = max(ratio, 0.65)
    if total <= 2:
        ratio *= 0.6
    return max(0.0, min(1.0, ratio))


def _ocr_search_score(text, qn, terms):
    """OCR 文本命中后的排序分；正文/文档高，短 Logo 水印碎片低。"""
    tn = _norm_text(text)
    if not tn:
        return None
    if qn and qn not in tn and not (len(terms) > 1 and all(t in tn for t in terms)):
        return None
    q = _ocr_match_quality(text, qn if qn in tn else (terms[0] if terms else qn))
    score = 0.72 + 0.18 * q
    if qn and tn == qn and len(qn) >= 2:
        score += 0.02
    return round(min(0.90, score), 3)


def _to_f16(vec):
    import numpy as np
    return np.asarray(vec, dtype=np.float16).tobytes()


def _from_f16(blob):
    import numpy as np
    return np.frombuffer(blob, dtype=np.float16).astype(np.float32)


def _image_ext(path):
    return os.path.splitext(path)[1].lower()


def _face_allowed(path):
    """人物识别只针对个人拍摄照片；网络素材里的动漫、表情包、网图不参与人脸聚类。"""
    parts = str(path or "").replace("\\", "/").split("/")
    return not any(seg in _FACE_SKIP_DIRS for seg in parts)


def _is_personal_capture(path):
    """判断是否个人拍摄目录（照片/视频），排序时优先于网络素材。"""
    p = str(path or "").replace("\\", "/")
    return "/01_拍摄照片/" in p or "/02_拍摄视频/" in p


class _ModelBundle:
    """一次加载三套本地模型；只有索引线程和搜索线程会用它。"""

    def __init__(self, model_dir, log=None):
        self.dir = model_dir
        self.log = log or (lambda *a, **k: None)
        self.ort = None
        self.np = None
        self.cv2 = None
        self.ocr = None
        self.tok = None
        self.text_sess = None
        self.vision_sess = None
        self.face_det = None
        self.face_rec = None
        self._text_lock = threading.Lock()
        self._load()

    def _log(self, msg):
        try:
            self.log(msg)
        except Exception:
            pass

    def _session(self, path, threads=2):
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        so.log_severity_level = 3
        return ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])

    def _load(self):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
        from rapidocr import RapidOCR

        self.np = np
        self.ort = ort
        sig = os.path.join(self.dir, "siglip2")
        face = os.path.join(self.dir, "face")
        self.tok = Tokenizer.from_file(os.path.join(sig, "tokenizer.json"))
        try:
            self.pad_id = int(self.tok.token_to_id("<pad>"))
        except Exception:
            self.pad_id = 0
        self.vision_sess = self._session(os.path.join(sig, "vision_model.onnx"), 2)
        self.text_sess = self._session(os.path.join(sig, "text_model.onnx"), 2)
        self.face_det = self._session(os.path.join(face, "detection.onnx"), 2)
        self.face_rec = self._session(os.path.join(face, "recognition.onnx"), 2)
        self.v_in = self.vision_sess.get_inputs()[0].name
        self.v_out = self._pick_output(self.vision_sess, ("pooler_output", "image_embeds"))
        self.t_in = self.text_sess.get_inputs()[0].name
        self.t_out = self._pick_output(self.text_sess, ("pooler_output", "text_embeds"))
        # RapidOCR 3.x 自带 PP-OCRv6 small ONNX 模型和字典，不需要再下 OCR 文件。
        try:
            params = {
                "Global.log_level": "error",
                "Global.max_side_len": 1600,
                "EngineConfig.onnxruntime.intra_op_num_threads": 2,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            }
            self.ocr = RapidOCR(params=params)
        except Exception as e:
            self._log("RapidOCR 参数未生效，使用默认参数：%s" % e)
            self.ocr = RapidOCR()
        try:
            import cv2
            self.cv2 = cv2
        except Exception as e:
            raise RuntimeError("缺少 opencv，无法进行人脸对齐：%s" % e)

    @staticmethod
    def _pick_output(sess, names):
        outs = sess.get_outputs()
        for o in outs:
            if o.name in names:
                return o.name
        # SigLIP 导出的第二项通常是 pooled embedding
        return outs[1].name if len(outs) > 1 else outs[0].name

    # ---------- SigLIP2 ----------
    def embed_text(self, text):
        np = self.np
        with self._text_lock:
            e = self.tok.encode(str(text or "")[:256])
            ids = list(e.ids)[:_SIGLIP_MAX_LEN]
            if len(ids) < _SIGLIP_MAX_LEN:
                ids += [self.pad_id] * (_SIGLIP_MAX_LEN - len(ids))
            arr = np.asarray([ids], dtype=np.int64)
            out = self.text_sess.run([self.t_out], {self.t_in: arr})[0]
            v = np.asarray(out[0], dtype=np.float32)
            n = float(np.linalg.norm(v))
            if n > 1e-8:
                v = v / n
            return v

    def embed_image(self, im):
        from PIL import Image
        np = self.np
        im = im.convert("RGB").resize((_SIGLIP_SIZE, _SIGLIP_SIZE), Image.BICUBIC)
        arr = np.asarray(im, dtype=np.float32)
        arr = (arr / 127.5 - 1.0).transpose(2, 0, 1)[None]
        out = self.vision_sess.run([self.v_out], {self.v_in: arr})[0]
        v = np.asarray(out[0], dtype=np.float32)
        n = float(np.linalg.norm(v))
        if n > 1e-8:
            v = v / n
        return v

    # ---------- OCR ----------
    def ocr_text(self, im):
        try:
            res = self.ocr(im)
        except Exception as e:
            self._log("OCR 调用失败：%s" % e)
            return ""
        txts = getattr(res, "txts", None)
        scores = getattr(res, "scores", None)
        if not txts:
            return ""
        out = []
        try:
            for i, t in enumerate(txts):
                sc = float(scores[i]) if scores is not None and i < len(scores) else 1.0
                t = str(t or "").strip()
                if t and sc >= 0.45:
                    out.append(t)
        except Exception:
            for t in txts or []:
                t = str(t or "").strip()
                if t:
                    out.append(t)
        return " ".join(out).strip()[:4000]

    # ---------- 人脸 ----------
    _FACE_TEMPLATE = None

    def _template(self):
        np = self.np
        if self._FACE_TEMPLATE is None:
            self._FACE_TEMPLATE = np.array(
                [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
                 [41.5493, 92.3655], [70.7299, 92.2041]], dtype=np.float32)
        return self._FACE_TEMPLATE

    @staticmethod
    def _geometry_ok(box, kp):
        """用 5 点关键点排除耳朵、后脑勺等退化成「人脸框」的误检。"""
        import numpy as np
        x1, y1, x2, y2 = [float(x) for x in box]
        w = max(1.0, x2 - x1)
        h = max(1.0, y2 - y1)
        ar = w / h
        if ar < 0.5 or ar > 1.9:
            return False
        kp = np.asarray(kp, dtype=np.float32)
        eye = kp[1] - kp[0]
        iod = float(np.linalg.norm(eye))
        if iod < 0.10 * w or iod > 0.90 * w:
            return False
        em = (kp[0] + kp[1]) * 0.5
        mm = (kp[3] + kp[4]) * 0.5
        axis = mm - em
        al = float(np.linalg.norm(axis))
        if al < 0.12 * h or al > 0.90 * h:
            return False
        cos = abs(float(np.dot(eye, axis)) / (iod * al + 1e-6))
        if cos > 0.80:
            return False
        mouth_w = float(np.linalg.norm(kp[4] - kp[3]))
        if mouth_w < 0.30 * iod or mouth_w > 2.5 * iod:
            return False
        ax = axis / (al + 1e-6)
        nv = kp[2] - em
        proj = float(np.dot(nv, ax))
        perp = float(np.linalg.norm(nv - ax * proj))
        if proj < -0.05 * al or proj > 1.05 * al or perp > 1.5 * iod:
            return False
        mx, my = w * 0.35, h * 0.35
        if (np.any(kp[:, 0] < x1 - mx) or np.any(kp[:, 0] > x2 + mx)
                or np.any(kp[:, 1] < y1 - my) or np.any(kp[:, 1] > y2 + my)):
            return False
        return True

    @staticmethod
    def _nms(boxes, scores, thresh=0.4):
        np = __import__("numpy")
        x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
        areas = (x2 - x1 + 1) * (y2 - y1 + 1)
        order = scores.argsort()[::-1]
        keep = []
        while order.size:
            i = int(order[0])
            keep.append(i)
            if order.size == 1:
                break
            xx1 = np.maximum(x1[i], x1[order[1:]])
            yy1 = np.maximum(y1[i], y1[order[1:]])
            xx2 = np.minimum(x2[i], x2[order[1:]])
            yy2 = np.minimum(y2[i], y2[order[1:]])
            inter = np.maximum(0, xx2 - xx1 + 1) * np.maximum(0, yy2 - yy1 + 1)
            ov = inter / (areas[i] + areas[order[1:]] - inter + 1e-6)
            order = order[1:][ov <= thresh]
        return keep

    def detect_faces(self, im):
        """返回 [(box, score, embedding), ...]；任何异常都交给上层做降级。"""
        from PIL import Image
        np = self.np
        cv2 = self.cv2
        rgb = im.convert("RGB")
        w, h = rgb.size
        if w < 24 or h < 24:
            return []
        scale = min(1.0, 640.0 / max(w, h))
        nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        resized = np.asarray(rgb.resize((nw, nh), Image.BICUBIC), dtype=np.float32)
        canvas = np.zeros((640, 640, 3), dtype=np.float32)
        canvas[:nh, :nw] = resized
        blob = ((canvas - 127.5) / 128.0).transpose(2, 0, 1)[None]
        inp_name = self.face_det.get_inputs()[0].name
        outs = self.face_det.run(None, {inp_name: blob})
        groups = {}
        for o in outs:
            arr = np.asarray(o)
            if arr.ndim == 2:
                groups.setdefault(arr.shape[1], []).append(arr)
        if not all(k in groups for k in (1, 4, 10)):
            return []
        all_boxes, all_scores, all_kps = [], [], []
        for st in (8, 16, 32):
            n = (640 // st) ** 2
            sc_arr = next((a for a in groups[1] if a.shape[0] == n * 2), None)
            bb_arr = next((a for a in groups[4] if a.shape[0] == n * 2), None)
            kp_arr = next((a for a in groups[10] if a.shape[0] == n * 2), None)
            if sc_arr is None:
                # 少数导出模型每个位置只用 1 个 anchor
                sc_arr = next((a for a in groups[1] if a.shape[0] == n), None)
                bb_arr = next((a for a in groups[4] if a.shape[0] == n), None)
                kp_arr = next((a for a in groups[10] if a.shape[0] == n), None)
                fmc = 1
            else:
                fmc = 2
            if sc_arr is None or bb_arr is None or kp_arr is None:
                continue
            fw = fh = 640 // st
            cy, cx = np.mgrid[:fh, :fw]
            centers = np.stack([cx, cy], axis=-1).astype(np.float32).reshape(-1, 2) * st
            centers = np.stack([centers] * fmc, axis=1).reshape(-1, 2)
            sc = sc_arr.reshape(-1)
            m = sc >= _FACE_MIN_SCORE
            if not m.any():
                continue
            p = centers[m]
            dist = bb_arr.reshape(-1, 4)[m] * st
            kp = kp_arr.reshape(-1, 5, 2)[m] * st + p[:, None, :]
            boxes = np.stack(
                [p[:, 0] - dist[:, 0], p[:, 1] - dist[:, 1], p[:, 0] + dist[:, 2], p[:, 1] + dist[:, 3]],
                axis=1) / scale
            boxes[:, 0] = np.clip(boxes[:, 0], 0, w)
            boxes[:, 1] = np.clip(boxes[:, 1], 0, h)
            boxes[:, 2] = np.clip(boxes[:, 2], 0, w)
            boxes[:, 3] = np.clip(boxes[:, 3], 0, h)
            size = np.minimum(boxes[:, 2] - boxes[:, 0], boxes[:, 3] - boxes[:, 1])
            ok = size >= _FACE_MIN_SIZE
            if not ok.any():
                continue
            all_boxes.append(boxes[ok])
            all_scores.append(sc[m][ok])
            all_kps.append(kp[ok] / scale)
        if not all_boxes:
            return []
        boxes = np.concatenate(all_boxes)
        scores = np.concatenate(all_scores)
        kps = np.concatenate(all_kps)
        keep = self._nms(boxes, scores, 0.4)
        keep = [i for i in keep if self._geometry_ok(boxes[i], kps[i])]
        if not keep:
            return []
        # 按置信度保留，最多 12 张脸，避免合影异常占用索引时间
        keep = keep[:12]
        arr_rgb = np.asarray(rgb)
        template = self._template()
        rec_in = self.face_rec.get_inputs()[0].name
        rec_out = self.face_rec.get_outputs()[0].name
        out = []
        for i in keep:
            kp = kps[i].astype(np.float32)
            try:
                M, _ = cv2.estimateAffinePartial2D(kp, template, method=cv2.LMEDS)
                if M is None:
                    continue
                crop = cv2.warpAffine(arr_rgb, M, (112, 112), borderValue=0.0)
                blob = ((crop.astype(np.float32) - 127.5) / 127.5).transpose(2, 0, 1)[None]
                v = np.asarray(self.face_rec.run([rec_out], {rec_in: blob})[0][0], dtype=np.float32)
                n = float(np.linalg.norm(v))
                if n > 1e-8:
                    v = v / n
                    out.append(([round(float(x), 1) for x in boxes[i]], round(float(scores[i]), 3), v))
            except Exception as e:
                self._log("人脸特征提取失败：%s" % e)
        return out

    def close(self):
        pass


class AISearchService:
    def __init__(self, data_dir, files_fn, media_fn, fid_fn, log_fn=None, model_dir=None):
        """
        files_fn() -> list[str] 当前图库里所有图片文件的绝对路径
        media_fn() -> list[dict] 与 /api/files 同结构的元数据（用于文件名/标签/信息检索）
        fid_fn(path) -> str      文件 id（给人物卡片封面用）
        """
        self.data_dir = data_dir
        self.model_dir = model_dir or os.environ.get("PHOTOWALL_AI_MODEL_DIR") or os.path.join(data_dir, "ai_models")
        self.db_path = os.path.join(data_dir, "ai_search.db")
        self.state_path = os.path.join(data_dir, "ai_state.json")
        self._files_fn = files_fn
        self._media_fn = media_fn
        self._fid_fn = fid_fn
        self._log_fn = log_fn or (lambda *a, **k: None)
        self._lock = threading.RLock()
        self._db_lock = threading.RLock()
        self._model_lock = threading.RLock()
        self._thread = None
        self._stop = False
        self._paused = False
        self._models = None
        self._vec_cache = {"ver": -1, "paths": [], "mat": None, "ts": 0.0}
        self._media_rows_lock = threading.RLock()
        self._media_rows_cache = None
        self._media_rows_ts = 0.0
        self._media_rows_ttl = 600.0
        self._media_disk_path = os.path.join(self.data_dir, "ai_media_cache.pkl")
        self._media_disk_tried = False
        self._media_refreshing = False
        self._media_gen = 0
        self._file_index = None
        self._ocr_cache = None
        self._text_vec_cache = {}
        self._counts_cache = {"ver": -1, "ts": 0.0, "val": None}
        self._counts_lock = threading.Lock()
        self._idx_version = 0
        self._media_fp = None
        self._status = {
            "phase": "disabled", "error": "", "download": None,
            "current": "", "started_at": 0, "last_done": "", "warm": False,
        }
        self._enabled = self._read_state()
        self._init_db()
        if self._enabled:
            # 不阻塞服务启动；只标记状态，第一次状态查询或后台线程会拉起索引
            self._status["phase"] = "starting"

    # ---------- 基础 ----------
    def _log(self, msg):
        try:
            self._log_fn("[AI] " + msg)
        except Exception:
            pass

    def _read_state(self):
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                return bool(json.load(f).get("enabled"))
        except Exception:
            return False

    def _write_state(self):
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"enabled": bool(self._enabled)}, f)
            os.replace(tmp, self.state_path)
        except Exception as e:
            self._log("写入状态失败：%s" % e)

    @contextmanager
    def _conn(self):
        with self._db_lock:
            c = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("PRAGMA synchronous=NORMAL")
                c.execute("PRAGMA busy_timeout=30000")
                yield c
            finally:
                c.close()

    def _init_db(self):
        os.makedirs(self.data_dir, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS ai_items (
                    path TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL DEFAULT 0,
                    size INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    ocr_text TEXT NOT NULL DEFAULT '',
                    ocr_ok INTEGER NOT NULL DEFAULT 0,
                    clip_ok INTEGER NOT NULL DEFAULT 0,
                    face_ok INTEGER NOT NULL DEFAULT 0,
                    face_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    updated TEXT NOT NULL DEFAULT '',
                    face_ver INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_ai_items_status ON ai_items(status);
                CREATE TABLE IF NOT EXISTS ai_meta (
                    key TEXT PRIMARY KEY,
                    val TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS ai_embeddings (
                    path TEXT PRIMARY KEY,
                    vec BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ai_faces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    face_idx INTEGER NOT NULL DEFAULT 0,
                    box TEXT NOT NULL DEFAULT '[]',
                    det_score REAL NOT NULL DEFAULT 0,
                    vec BLOB NOT NULL,
                    person_id INTEGER NOT NULL DEFAULT 0,
                    updated TEXT NOT NULL DEFAULT '',
                    UNIQUE(path, face_idx)
                );
                CREATE INDEX IF NOT EXISTS idx_ai_faces_person ON ai_faces(person_id);
                CREATE INDEX IF NOT EXISTS idx_ai_faces_path ON ai_faces(path);
                CREATE TABLE IF NOT EXISTS ai_people (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL DEFAULT '',
                    cover_face_id INTEGER NOT NULL DEFAULT 0,
                    face_count INTEGER NOT NULL DEFAULT 0,
                    centroid BLOB,
                    created TEXT NOT NULL DEFAULT '',
                    updated TEXT NOT NULL DEFAULT ''
                );
                """
            )
            cols = [str(r[1]) for r in c.execute("PRAGMA table_info(ai_items)").fetchall()]
            if "face_ver" not in cols:
                c.execute("ALTER TABLE ai_items ADD COLUMN face_ver INTEGER NOT NULL DEFAULT 0")
            c.commit()
        self._face_built_ver = self._meta_get_int("face_built_ver", 0)
        self._face_scope_ver = self._meta_get_int("face_scope_ver", 0)

    @staticmethod
    def _meta_get(c, key, default=""):
        r = c.execute("SELECT val FROM ai_meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    @staticmethod
    def _meta_set(c, key, val):
        c.execute("INSERT INTO ai_meta(key, val) VALUES(?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET val=excluded.val", (key, str(val)))

    def _meta_get_int(self, key, default=0):
        try:
            with self._conn() as c:
                return int(self._meta_get(c, key, str(default)) or default)
        except Exception:
            return int(default)

    def _face_built_ok(self):
        return int(getattr(self, "_face_built_ver", 0) or 0) >= _FACE_PIPELINE_VER

    def _face_scope_ok(self):
        return int(getattr(self, "_face_scope_ver", 0) or 0) >= _FACE_SCOPE_VER

    def _apply_face_scope_filter(self):
        """清掉网络素材里的人脸记录并让聚类重建；只跑一次。"""
        with self._conn() as c:
            bad_faces = []
            for fid, p, score in c.execute("SELECT id, path, det_score FROM ai_faces").fetchall():
                if (not _face_allowed(p)) or float(score or 0) < _FACE_MIN_SCORE:
                    bad_faces.append((int(fid),))
            if bad_faces:
                c.executemany("DELETE FROM ai_faces WHERE id=?", bad_faces)
            bad_items = []
            for p, cnt in c.execute("SELECT path, face_count FROM ai_items").fetchall():
                if not _face_allowed(p) and int(cnt or 0) > 0:
                    bad_items.append((p,))
            if bad_items:
                c.executemany(
                    "UPDATE ai_items SET face_count=0, face_ver=?, updated=? WHERE path=?",
                    [( _FACE_PIPELINE_VER, _now_iso(), p[0]) for p in bad_items],
                )
            # 按剩余人脸重新校准每张图片的人脸数（低分误检被清掉后可能从有变无）
            c.execute(
                "UPDATE ai_items SET face_count=(SELECT COUNT(*) FROM ai_faces f WHERE f.path=ai_items.path)"
            )
            self._meta_set(c, "face_scope_ver", str(_FACE_SCOPE_VER))
            removed = len(bad_faces)
            if removed > 0:
                self._meta_set(c, "face_built_ver", "0")
            c.commit()
        self._face_scope_ver = _FACE_SCOPE_VER
        if removed > 0:
            self._face_built_ver = 0
            self._idx_version += 1
        self._log("人物范围过滤：移除网络素材/低分误检人脸 %d 张" % removed)

    def _set(self, **kw):
        with self._lock:
            self._status.update(kw)

    def _stage(self, phase, **kw):
        with self._lock:
            self._status["phase"] = phase
            self._status.update(kw)

    def _counts(self):
        ver = self._idx_version
        now = time.time()
        with self._counts_lock:
            cc = self._counts_cache
            if cc.get("val") is not None and cc.get("ver") == ver and now - cc.get("ts", 0.0) < 1.0:
                return dict(cc["val"])
        try:
            with self._conn() as c:
                r = c.execute(
                    "SELECT COUNT(*), "
                    "COALESCE(SUM(CASE WHEN status='done' THEN 1 ELSE 0 END),0), "
                    "COALESCE(SUM(CASE WHEN status='error' THEN 1 ELSE 0 END),0), "
                    "COALESCE(SUM(ocr_ok),0), COALESCE(SUM(clip_ok),0), "
                    "COALESCE(SUM(face_ok),0), COALESCE(SUM(face_count),0) FROM ai_items"
                ).fetchone()
                people = c.execute("SELECT COUNT(*) FROM ai_people").fetchone()[0]
                face_pending = c.execute(
                    "SELECT COUNT(*) FROM ai_items WHERE status='done' AND face_ver<? AND face_count>0",
                    (_FACE_PIPELINE_VER,),
                ).fetchone()[0]
            total, done, errs, ocr, clip, face, faces = [int(x or 0) for x in r]
            val = {
                "total": total, "indexed": done, "errors": errs,
                "pending": max(0, total - done - errs),
                "ocr_done": ocr, "clip_done": clip, "face_done": face,
                "faces": faces, "people": int(people or 0),
                "face_pending": int(face_pending or 0),
            }
            with self._counts_lock:
                self._counts_cache = {"ver": ver, "ts": now, "val": dict(val)}
            return val
        except Exception:
            return {"total": 0, "indexed": 0, "errors": 0, "pending": 0,
                    "ocr_done": 0, "clip_done": 0, "face_done": 0, "faces": 0, "people": 0,
                    "face_pending": 0}

    def models_ready(self):
        for m in _MODEL_MANIFEST:
            p = os.path.join(self.model_dir, m["rel"])
            try:
                if os.path.isfile(p) and os.path.getsize(p) >= int(m["size"] * 0.97):
                    continue
            except Exception:
                pass
            return False
        return True

    def _model_progress(self):
        done = 0
        for m in _MODEL_MANIFEST:
            p = os.path.join(self.model_dir, m["rel"])
            try:
                if os.path.isfile(p):
                    done += min(os.path.getsize(p), m["size"])
            except Exception:
                pass
        return done

    def status(self):
        enabled = bool(self._enabled)
        if enabled and (self._thread is None or not self._thread.is_alive()):
            self._ensure_thread()
        with self._lock:
            st = dict(self._status)
            if st.get("download"):
                st["download"] = dict(st["download"])
        cnt = self._counts()
        st.update(cnt)
        st["enabled"] = enabled
        st["models_ready"] = self.models_ready()
        st["model_dir"] = self.model_dir
        st["semantic_ready"] = bool(self._models is not None and cnt["clip_done"] > 0)
        st["percent"] = round(100.0 * cnt["indexed"] / cnt["total"], 1) if cnt["total"] else (100.0 if enabled and st.get("phase") == "ready" else 0.0)
        if (enabled and cnt["face_pending"] > 0 and cnt["pending"] == 0
                and cnt["indexed"] >= cnt["total"] and cnt["total"] > 0):
            st["percent"] = round(100.0 * (cnt["total"] - cnt["face_pending"]) / cnt["total"], 1)
        if not self._face_built_ok():
            st["people"] = 0
        if not enabled:
            st["phase"] = "disabled"
            st["download"] = None
        elif (st.get("phase") in ("disabled", "starting") and cnt["pending"] == 0
              and cnt["face_pending"] == 0 and self._face_built_ok() and cnt["total"] > 0):
            st["phase"] = "ready"
        return st

    # ---------- 开关/控制 ----------
    def enable(self):
        with self._lock:
            self._enabled = True
            self._stop = False
            self._status["phase"] = "starting"
            self._status["error"] = ""
            self._status["download"] = None
        self._write_state()
        self._ensure_thread()
        return self.status()

    def disable(self):
        with self._lock:
            self._enabled = False
            self._stop = False
        self._write_state()
        self._set(phase="disabled", error="", download=None, current="")
        return self.status()

    def pause(self):
        with self._lock:
            self._paused = True
        if self._enabled:
            self._set(phase="paused")
        return self.status()

    def resume(self):
        with self._lock:
            self._paused = False
        if self._enabled and (self._thread is None or not self._thread.is_alive()):
            self._ensure_thread()
        return self.status()

    def retry(self):
        with self._lock:
            self._enabled = True
            self._stop = False
            self._status["error"] = ""
            self._status["download"] = None
        self._write_state()
        self._ensure_thread()
        return self.status()

    def rebuild(self):
        with self._conn() as c:
            c.executescript(
                "DELETE FROM ai_items; DELETE FROM ai_embeddings; DELETE FROM ai_faces; "
                "DELETE FROM ai_people; DELETE FROM ai_meta WHERE key='face_built_ver'; "
                "DELETE FROM sqlite_sequence WHERE name IN ('ai_faces','ai_people');"
            )
            c.commit()
        self._face_built_ver = 0
        try:
            bp = self._face_names_backup_path()
            if os.path.exists(bp):
                os.remove(bp)
        except Exception:
            pass
        self._idx_version += 1
        self._vec_cache = {"ver": -1, "paths": [], "mat": None}
        self._media_fp = None
        with self._lock:
            self._enabled = True
            self._paused = False
            self._stop = False
        self._write_state()
        self._ensure_thread()
        return self.status()

    def _ensure_thread(self):
        with self._lock:
            if not self._enabled:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(target=self._worker, name="photowall-ai-index", daemon=True)
            self._thread = t
            t.start()

    # ---------- 模型下载/加载 ----------
    @staticmethod
    def _download_one(urls, dest, expected_size, progress_cb):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        last_err = None
        for url in urls:
            tmp = dest + ".part"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "PhotoWall-AI/1.0"})
                with urllib.request.urlopen(req, timeout=45) as r, open(tmp, "wb") as f:
                    total = int(r.headers.get("Content-Length") or expected_size or 0)
                    got = 0
                    last_cb = 0.0
                    while True:
                        b = r.read(1 << 20)
                        if not b:
                            break
                        f.write(b)
                        got += len(b)
                        now = time.time()
                        if now - last_cb > 0.25:
                            last_cb = now
                            progress_cb(got, total)
                if expected_size and os.path.getsize(tmp) < int(expected_size * 0.97):
                    raise IOError("文件大小不完整：%s" % os.path.getsize(tmp))
                os.replace(tmp, dest)
                return True
            except Exception as e:
                last_err = e
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except Exception:
                    pass
        raise RuntimeError("模型下载失败（%s）：%s" % (os.path.basename(dest), last_err))

    def _ensure_models(self):
        if self.models_ready():
            return True
        missing = []
        for m in _MODEL_MANIFEST:
            p = os.path.join(self.model_dir, m["rel"])
            try:
                ok = os.path.isfile(p) and os.path.getsize(p) >= int(m["size"] * 0.97)
            except Exception:
                ok = False
            if not ok:
                missing.append((m, p))
        total_bytes = sum(m["size"] for m, _ in missing)
        done_bytes = 0
        self._log("开始下载模型：%d 个文件，约 %.0f MB" % (len(missing), total_bytes / 1048576.0))
        for idx, (m, dest) in enumerate(missing):
            if not self._enabled or self._stop:
                return False
            base_done = done_bytes

            def cb(got, total, _idx=idx, _rel=m["rel"], _base=base_done, _total=total_bytes):
                all_done = _base + got
                pct = min(99.9, 100.0 * all_done / max(1, _total))
                self._set(phase="downloading", download={
                    "file_index": _idx + 1, "files_total": len(missing),
                    "current": _rel, "bytes_done": all_done, "bytes_total": _total,
                    "file_done": got, "file_total": total, "percent": round(pct, 1),
                })

            try:
                self._download_one(m["urls"], dest, m["size"], cb)
                done_bytes += m["size"]
            except Exception as e:
                self._stage("error", error=str(e), download=None,
                            last_hint="无网络时可把模型文件手动放到 %s" % self.model_dir)
                self._log("模型下载失败：%s" % e)
                return False
        self._set(download=None, current="")
        self._log("模型下载完成")
        return True

    def _ensure_loaded(self):
        if self._models is not None:
            return True
        with self._model_lock:
            if self._models is not None:
                return True
            self._stage("loading", error="")
            t0 = time.time()
            self._models = _ModelBundle(self.model_dir, self._log)
            self._log("模型加载完成，用时 %.1fs" % (time.time() - t0))
        return True

    # ---------- 索引 ----------
    def _image_files(self):
        try:
            files = self._files_fn() or []
        except Exception:
            files = []
        out = []
        for p in files:
            if _image_ext(p) in _AI_IMAGE_EXTS:
                out.append(p)
        return out

    def _sync_index(self, force=False):
        files = self._image_files()
        fp = hash(tuple(files))
        if not force and fp == self._media_fp:
            with self._conn() as c:
                return int(c.execute("SELECT COUNT(*) FROM ai_items WHERE status='pending'").fetchone()[0] or 0)
        self._media_fp = fp
        present = set(files)
        stats = {}
        for p in files:
            try:
                st = os.stat(p)
                stats[p] = (int(st.st_mtime_ns), int(st.st_size))
            except Exception:
                stats.pop(p, None)
        present = set(stats)
        changed = False
        with self._conn() as c:
            rows = c.execute("SELECT path, mtime_ns, size, status FROM ai_items").fetchall()
            old = {r[0]: (int(r[1] or 0), int(r[2] or 0), r[3]) for r in rows}
            removed = [p for p in old if p not in present]
            if removed:
                changed = True
                c.executemany("DELETE FROM ai_items WHERE path=?", [(p,) for p in removed])
                c.executemany("DELETE FROM ai_embeddings WHERE path=?", [(p,) for p in removed])
                c.executemany("DELETE FROM ai_faces WHERE path=?", [(p,) for p in removed])
            reset = []
            new = []
            for p, (mt, sz) in stats.items():
                if p not in old:
                    new.append((p, mt, sz))
                else:
                    omt, osz, _ = old[p]
                    if omt != mt or osz != sz:
                        reset.append(p)
                        c.execute("DELETE FROM ai_embeddings WHERE path=?", (p,))
                        c.execute("DELETE FROM ai_faces WHERE path=?", (p,))
                        c.execute(
                            "UPDATE ai_items SET mtime_ns=?, size=?, status='pending', ocr_text='', "
                            "ocr_ok=0, clip_ok=0, face_ok=0, face_count=0, error='', updated='', face_ver=0 "
                            "WHERE path=?",
                            (mt, sz, p),
                        )
            if reset:
                changed = True
            if new:
                changed = True
                c.executemany(
                    "INSERT OR REPLACE INTO ai_items(path, mtime_ns, size, status) VALUES(?,?,?,'pending')",
                    new,
                )
            if removed or reset:
                self._recalc_people(c)
            c.commit()
            pending = c.execute("SELECT COUNT(*) FROM ai_items WHERE status='pending'").fetchone()[0]
        if changed:
            self._idx_version += 1
            self._vec_cache = {"ver": -1, "paths": [], "mat": None}
            self._log("索引对账：新增 %d，变更 %d，移除 %d，待处理 %d" % (len(new), len(reset), len(removed), pending))
        return int(pending)

    def _recalc_people(self, c):
        rows = c.execute("SELECT id, vec, person_id, path, face_idx FROM ai_faces ORDER BY id").fetchall()
        names = {int(r[0]): r[1] for r in c.execute("SELECT id, name FROM ai_people").fetchall()}
        if not rows:
            c.execute("DELETE FROM ai_people")
            return
        counts = {}
        sums = {}
        covers = {}
        valid = set()
        for fid_, blob, pid, path, _idx in rows:
            pid = int(pid or 0)
            if pid <= 0 or pid not in names:
                continue
            v = _from_f16(blob)
            valid.add(pid)
            counts[pid] = counts.get(pid, 0) + 1
            if pid in sums:
                sums[pid] = sums[pid] + v
            else:
                sums[pid] = v.copy()
            if pid not in covers:
                covers[pid] = int(fid_)
        if valid:
            c.execute("DELETE FROM ai_people WHERE id NOT IN (%s)" % ",".join("?" * len(valid)),
                      tuple(valid))
            now = _now_iso()
            for pid in valid:
                v = sums[pid]
                n = float(__import__("numpy").linalg.norm(v))
                if n > 1e-8:
                    v = v / n
                c.execute(
                    "UPDATE ai_people SET face_count=?, centroid=?, cover_face_id=?, updated=? WHERE id=?",
                    (counts[pid], _to_f16(v), covers.get(pid, 0), now, pid),
                )
        else:
            c.execute("DELETE FROM ai_people")

    def _open_image(self, path):
        from PIL import Image, ImageOps
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except Exception:
            pass
        im = Image.open(path)
        im.load()
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:
            pass
        if getattr(im, "is_animated", False):
            try:
                im.seek(0)
            except Exception:
                pass
        im = im.convert("RGB")
        w, h = im.size
        if max(w, h) > 1600:
            k = 1600.0 / max(w, h)
            im = im.resize((max(1, int(w * k)), max(1, int(h * k))), Image.LANCZOS)
        return im

    def _face_names_backup_path(self):
        return os.path.join(self.data_dir, "ai_face_names_backup.json")

    def _prepare_face_backup(self):
        """人脸重识别前，先把已命名人物记过的照片路径存一份，重聚类后再按路径重合度把名字接回去。"""
        path = self._face_names_backup_path()
        if os.path.exists(path):
            return
        data = []
        try:
            with self._conn() as c:
                rows = c.execute("SELECT id, name FROM ai_people WHERE name<>''").fetchall()
                for pid, name in rows:
                    ps = [r[0] for r in c.execute(
                        "SELECT DISTINCT path FROM ai_faces WHERE person_id=?", (int(pid),)
                    ).fetchall()]
                    if ps:
                        data.append({"name": str(name), "paths": ps})
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception as e:
            self._log("保存人物命名备份失败：%s" % e)

    def _store_face_unassigned(self, c, path, face_idx, box, score, vec):
        now = _now_iso()
        c.execute(
            "INSERT INTO ai_faces(path, face_idx, box, det_score, vec, person_id, updated) "
            "VALUES(?,?,?,?,?,0,?)",
            (path, face_idx, json.dumps(box), float(score), _to_f16(vec), now),
        )

    def _assign_face(self, c, path, face_idx, box, score, vec):
        np = __import__("numpy")
        rows = c.execute("SELECT id, face_count, centroid FROM ai_people").fetchall()
        best_id, best_sim = 0, -1.0
        if rows:
            v = _from_f16(_to_f16(vec))
            cents = []
            ids = []
            for pid, cnt, blob in rows:
                if not blob:
                    continue
                cv = _from_f16(blob)
                n = float(np.linalg.norm(cv))
                if n > 1e-8:
                    cv = cv / n
                cents.append(cv)
                ids.append(int(pid))
            if cents:
                sims = np.asarray(cents, dtype=np.float32) @ v
                j = int(np.argmax(sims))
                best_sim = float(sims[j])
                best_id = ids[j]
        now = _now_iso()
        cur = c.execute(
            "INSERT INTO ai_faces(path, face_idx, box, det_score, vec, person_id, updated) "
            "VALUES(?,?,?,?,?,0,?)",
            (path, face_idx, json.dumps(box), float(score), _to_f16(vec), now),
        )
        face_id = int(cur.lastrowid)
        if best_id and best_sim >= _FACE_CLUSTER_SIM:
            pid = best_id
            old = c.execute("SELECT face_count, centroid FROM ai_people WHERE id=?", (pid,)).fetchone()
            cnt = int(old[0] or 0) if old else 0
            if old and old[1]:
                cv = _from_f16(old[1])
                total = cv * max(1, cnt) + vec
                n = float(np.linalg.norm(total))
                cv = total / n if n > 1e-8 else vec
            else:
                cv = vec
            c.execute(
                "UPDATE ai_people SET face_count=?, centroid=?, updated=? WHERE id=?",
                (cnt + 1, _to_f16(cv), now, pid),
            )
            c.execute("UPDATE ai_faces SET person_id=? WHERE id=?", (pid, face_id))
        else:
            cur = c.execute(
                "INSERT INTO ai_people(name, cover_face_id, face_count, centroid, created, updated) "
                "VALUES('', ?, 1, ?, ?, ?)",
                (face_id, _to_f16(vec), now, now),
            )
            pid = int(cur.lastrowid)
            c.execute("UPDATE ai_faces SET person_id=? WHERE id=?", (pid, face_id))

    def _process_item(self, path, mtime_ns, size):
        ocr_text, ocr_ok = "", 0
        clip_ok, face_ok, face_count = 0, 0, 0
        face_list = []
        vec = None
        warn = []
        im = self._open_image(path)   # 解码失败直接抛给外层记为 error
        models = self._models
        # OCR
        try:
            ocr_text = models.ocr_text(im)
            ocr_ok = 1
        except Exception as e:
            warn.append("ocr:%s" % str(e)[:120])
        # SigLIP2
        try:
            vec = models.embed_image(im)
            clip_ok = 1
        except Exception as e:
            warn.append("clip:%s" % str(e)[:120])
        # 人脸（检测失败不影响 OCR/语义；网络素材不参与人物聚类）
        if _face_allowed(path):
            try:
                face_list = models.detect_faces(im)
                face_ok = 1
                face_count = len(face_list)
            except Exception as e:
                warn.append("face:%s" % str(e)[:120])
        else:
            face_ok = 1
            face_count = 0
        now = _now_iso()
        with self._conn() as c:
            c.execute("DELETE FROM ai_faces WHERE path=?", (path,))
            c.execute("DELETE FROM ai_embeddings WHERE path=?", (path,))
            if clip_ok and vec is not None:
                c.execute(
                    "INSERT OR REPLACE INTO ai_embeddings(path, vec) VALUES(?,?)",
                    (path, _to_f16(vec)),
                )
            face_built = self._face_built_ok()
            for idx, (box, score, fv) in enumerate(face_list):
                if face_built:
                    self._assign_face(c, path, idx, box, score, fv)
                else:
                    self._store_face_unassigned(c, path, idx, box, score, fv)
            c.execute(
                "UPDATE ai_items SET status='done', ocr_text=?, ocr_ok=?, clip_ok=?, face_ok=?, "
                "face_count=?, error=?, updated=?, face_ver=? WHERE path=?",
                (ocr_text, ocr_ok, clip_ok, face_ok, face_count, "; ".join(warn), now,
                 _FACE_PIPELINE_VER, path),
            )
            c.commit()
        self._idx_version += 1
        return face_count

    def _mark_error(self, path, err):
        try:
            with self._conn() as c:
                c.execute(
                    "UPDATE ai_items SET status='error', error=?, updated=? WHERE path=?",
                    (str(err)[:500], _now_iso(), path),
                )
                c.commit()
        except Exception:
            pass
        self._idx_version += 1

    def _face_refresh_batch(self):
        """只重跑人脸（不重跑 OCR/语义）；4 路并行解码与检测，主线程统一落库。"""
        if not self._ensure_loaded():
            return 0
        self._prepare_face_backup()
        skip_sql = "".join(" AND path NOT LIKE ?" for _ in _FACE_SKIP_DIRS)
        with self._conn() as c:
            rows = c.execute(
                "SELECT path FROM ai_items WHERE status='done' AND face_ver<? AND face_count>0"
                + skip_sql +
                " ORDER BY rowid LIMIT 48",
                [_FACE_PIPELINE_VER] + ["%" + d + "%" for d in _FACE_SKIP_DIRS],
            ).fetchall()
        paths = [r[0] for r in rows if _face_allowed(r[0])]
        if not paths:
            return 0
        models = self._models
        try:
            models._template()
        except Exception:
            pass

        def work(p):
            try:
                im = self._open_image(p)
                faces = models.detect_faces(im)
                return (p, faces, 1, "")
            except Exception as e:
                return (p, [], 0, str(e)[:120])

        workers = min(8, max(1, len(paths)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pw-face") as ex:
            results = list(ex.map(work, paths))
        now = _now_iso()
        with self._conn() as c:
            for p, faces, ok, warn in results:
                if not ok:
                    # 单张解码失败不丢旧记录，也不阻塞整库刷新
                    c.execute("UPDATE ai_items SET face_ver=?, updated=? WHERE path=?",
                              (_FACE_PIPELINE_VER, now, p))
                    continue
                c.execute("DELETE FROM ai_faces WHERE path=?", (p,))
                for idx, (box, score, vec) in enumerate(faces):
                    self._store_face_unassigned(c, p, idx, box, score, vec)
                c.execute(
                    "UPDATE ai_items SET face_ok=1, face_count=?, face_ver=?, updated=? WHERE path=?",
                    (len(faces), _FACE_PIPELINE_VER, now, p),
                )
            c.commit()
        self._idx_version += 1
        self._set(current=os.path.basename(paths[0]), phase="indexing")
        return len(paths)

    @staticmethod
    def _cluster_vectors(vecs, det_scores):
        """全量人脸向量离线聚类：高相似连边 + 簇质心合并 + 离群点剔除。"""
        import numpy as np
        n = len(vecs)
        if n == 0:
            return np.zeros(0, dtype=np.int32), np.zeros(0, dtype=np.int32)
        V = np.stack(vecs, axis=0).astype(np.float32)
        norms = np.linalg.norm(V, axis=1)
        norms[norms < 1e-8] = 1.0
        V = V / norms[:, None]

        parent = list(range(n))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        # 1) 高相似边（只覆盖 i<j 的上三角）
        block = 512
        for start in range(0, n, block):
            end = min(n, start + block)
            S = V[start:end] @ V.T
            ri, cj = np.nonzero(S >= _FACE_LINK_SIM)
            if ri.size == 0:
                continue
            keep = cj > (ri + start)
            for a, b in zip(ri[keep].tolist(), cj[keep].tolist()):
                union(start + int(a), int(b))

        def compact(labs):
            mp = {}
            out = np.empty(n, dtype=np.int32)
            for i in range(n):
                v = int(labs[i])
                if v not in mp:
                    mp[v] = len(mp)
                out[i] = mp[v]
            return out, len(mp)

        labels, k = compact([find(i) for i in range(n)])

        def centroids(lbls, kk):
            C = np.zeros((kk, V.shape[1]), dtype=np.float32)
            np.add.at(C, lbls, V)
            nn = np.linalg.norm(C, axis=1)
            nn[nn < 1e-8] = 1.0
            return C / nn[:, None]

        # 2) 质心合并：把被拆开的同一个人重新并回一组
        for _ in range(8):
            C = centroids(labels, k)
            S = C @ C.T
            np.fill_diagonal(S, -9.0)
            ii, jj = np.nonzero(np.triu(S >= _FACE_MERGE_SIM, 1))
            if ii.size == 0:
                break
            mp2 = list(range(k))

            def f2(a):
                while mp2[a] != a:
                    mp2[a] = mp2[mp2[a]]
                    a = mp2[a]
                return a

            for a, b in zip(ii.tolist(), jj.tolist()):
                ra, rb = f2(int(a)), f2(int(b))
                if ra != rb:
                    mp2[rb] = ra
            new_labs = np.asarray([f2(int(x)) for x in labels], dtype=np.int32)
            labels, k2 = compact(new_labs)
            if k2 >= k:
                break
            k = k2

        # 3) 离群点清理：跟本簇质心明显不像的，重新找最像的簇，否则独立成组
        C = centroids(labels, k)
        sims = np.sum(V * C[labels], axis=1)
        sizes = np.bincount(labels, minlength=k)
        out_idx = np.nonzero((sims < 0.20) & (sizes[labels] > 1))[0]
        if out_idx.size:
            B = V[out_idx] @ C.T
            for row, i in enumerate(out_idx.tolist()):
                cur = int(labels[i])
                B[row, cur] = -9.0
                best = int(np.argmax(B[row]))
                if float(B[row, best]) >= _FACE_CLUSTER_SIM:
                    labels[i] = best
                else:
                    labels[i] = k
                    k += 1
            labels, k = compact(labels)

        # 覆盖人脸 id 的 det_score 作为封面优先级
        return labels, np.asarray(det_scores, dtype=np.float32)

    def _rebuild_people_all(self):
        """全部人脸落库后做一次全局重聚类，并把旧人物名字按照片路径重合度接回去。"""
        import numpy as np
        self._prepare_face_backup()
        backup = []
        try:
            with open(self._face_names_backup_path(), "r", encoding="utf-8") as f:
                backup = json.load(f) or []
        except Exception:
            backup = []
        with self._conn() as c:
            rows = [r for r in c.execute("SELECT id, path, det_score, vec FROM ai_faces ORDER BY id").fetchall()
                    if _face_allowed(r[1])]
            now = _now_iso()
            c.execute("DELETE FROM ai_people")
            c.execute("DELETE FROM sqlite_sequence WHERE name='ai_people'")
            if not rows:
                c.execute("UPDATE ai_items SET face_ver=? WHERE status='done'", (_FACE_PIPELINE_VER,))
                self._meta_set(c, "face_built_ver", str(_FACE_PIPELINE_VER))
                c.commit()
                self._face_built_ver = _FACE_PIPELINE_VER
                self._idx_version += 1
                return
            vecs, dets = [], []
            for _fid, _p, score, blob in rows:
                try:
                    vecs.append(_from_f16(blob))
                    dets.append(float(score or 0))
                except Exception:
                    vecs.append(np.zeros(512, dtype=np.float32))
                    dets.append(0.0)
            labels, _ = self._cluster_vectors(vecs, dets)
            groups = {}
            for i, lab in enumerate(labels.tolist()):
                groups.setdefault(int(lab), []).append(i)
            path_to_labs = {}
            for i, (_fid, p, _s, _b) in enumerate(rows):
                path_to_labs.setdefault(p, set()).add(int(labels[i]))
            name_for = {}
            for ent in backup:
                nm = str(ent.get("name") or "").strip()
                ps = ent.get("paths") or []
                if not nm or not ps:
                    continue
                cnt = {}
                for p in ps:
                    for lab in path_to_labs.get(p, ()):
                        cnt[lab] = cnt.get(lab, 0) + 1
                if not cnt:
                    continue
                best_lab, best_n = max(cnt.items(), key=lambda kv: kv[1])
                if best_n > 0 and best_lab not in name_for:
                    name_for[best_lab] = nm[:40]
            n_new = 0
            for lab, idxs in groups.items():
                sub = np.stack([vecs[i] for i in idxs], axis=0).astype(np.float32)
                cen = sub.mean(axis=0)
                nn = float(np.linalg.norm(cen))
                cen = cen / nn if nn > 1e-8 else cen
                cover_i = max(idxs, key=lambda i: dets[i])
                cover_fid = int(rows[cover_i][0])
                cur = c.execute(
                    "INSERT INTO ai_people(name, cover_face_id, face_count, centroid, created, updated) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (name_for.get(lab, ""), cover_fid, len(idxs), _to_f16(cen), now, now),
                )
                pid = int(cur.lastrowid)
                c.executemany("UPDATE ai_faces SET person_id=? WHERE id=?",
                              [(pid, int(rows[i][0])) for i in idxs])
                n_new += 1
            c.execute("UPDATE ai_items SET face_ver=? WHERE status='done'", (_FACE_PIPELINE_VER,))
            self._meta_set(c, "face_built_ver", str(_FACE_PIPELINE_VER))
            c.commit()
        self._face_built_ver = _FACE_PIPELINE_VER
        self._idx_version += 1
        self._log("人脸重聚类完成：%d 张脸 -> %d 组" % (len(rows), n_new))

    def _worker(self):
        try:
            while self._enabled and not self._stop:
                if not self.models_ready():
                    if not self._ensure_models():
                        return
                if not self._ensure_loaded():
                    return
                if self._paused:
                    self._set(phase="paused")
                    time.sleep(0.35)
                    continue
                pending = self._sync_index(force=False)
                if pending > 0:
                    self._stage("indexing", error="", download=None)
                    with self._conn() as c:
                        row = c.execute(
                            "SELECT path, mtime_ns, size FROM ai_items WHERE status='pending' "
                            "ORDER BY rowid LIMIT 1"
                        ).fetchone()
                    if not row:
                        time.sleep(0.2)
                        continue
                    path, mt, sz = row[0], int(row[1] or 0), int(row[2] or 0)
                    self._set(current=os.path.basename(path),
                              started_at=self._status.get("started_at") or time.time())
                    try:
                        self._process_item(path, mt, sz)
                        self._idx_version += 1
                    except Exception as e:
                        self._log("索引失败 %s: %s" % (os.path.basename(path), e))
                        self._mark_error(path, e)
                        self._set(last_error=str(e)[:200])
                    self._set(last_done=os.path.basename(path))
                    if _INDEX_CHUNK_SLEEP:
                        time.sleep(_INDEX_CHUNK_SLEEP)
                    continue
                # 索引已齐：人物范围过滤一次（去掉网络素材里的动漫/表情包人脸）
                if not self._face_scope_ok():
                    self._stage("indexing", error="", download=None)
                    self._apply_face_scope_filter()
                    continue
                # 索引已齐：如人脸流水线升级，只补跑人脸并全局重聚类
                if not self._face_built_ok():
                    cnt = self._counts()
                    if cnt["face_pending"] > 0:
                        self._stage("indexing", error="", download=None)
                        self._set(started_at=self._status.get("started_at") or time.time())
                        n = self._face_refresh_batch()
                        if n <= 0:
                            time.sleep(0.2)
                        continue
                    self._set(phase="indexing", current="", download=None)
                    self._rebuild_people_all()
                    self._set(phase="ready", current="")
                    continue
                # 没活了就每 2 秒轻量对账一次，导入新照片后自动继续
                self._set(phase="ready", current="", download=None)
                time.sleep(2.0)
        except Exception as e:
            self._log("索引线程异常：%s\n%s" % (e, traceback.format_exc(limit=5)))
            self._stage("error", error=str(e)[:500])
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
                should_close = not self._enabled
            if should_close:
                with self._model_lock:
                    if self._models is not None:
                        try:
                            self._models.close()
                        except Exception:
                            pass
                        self._models = None

    # ---------- 向量缓存/语义检索 ----------
    def _load_vec_cache(self):
        now = time.time()
        cache = self._vec_cache
        if cache.get("mat") is not None:
            if cache.get("ver") == self._idx_version:
                return cache
            # 后台索引持续增加向量时，不必每来一张就整库重载矩阵；十几秒内复用旧矩阵即可
            if now - float(cache.get("ts") or 0.0) < 12.0:
                return cache
        import numpy as np
        with self._conn() as c:
            rows = c.execute(
                "SELECT e.path, e.vec FROM ai_embeddings e JOIN ai_items i ON i.path=e.path "
                "WHERE i.clip_ok=1"
            ).fetchall()
        if not rows:
            return {"ver": self._idx_version, "paths": [], "mat": None}
        paths = []
        vecs = []
        for p, blob in rows:
            try:
                v = _from_f16(blob)
            except Exception:
                continue
            paths.append(p)
            vecs.append(v)
        mat = np.stack(vecs, axis=0).astype(np.float32) if vecs else None
        if mat is not None:
            norms = np.linalg.norm(mat, axis=1)
            norms[norms < 1e-8] = 1.0
            mat = mat / norms[:, None]
        self._vec_cache = {"ver": self._idx_version, "paths": paths, "mat": mat, "ts": time.time()}
        return self._vec_cache

    def search_semantic(self, query, top_k=None, min_cos=None, rel=None):
        if not self._enabled or self._models is None or not str(query or "").strip():
            return []
        cache = self._load_vec_cache()
        if cache.get("mat") is None or not cache["paths"]:
            return []
        try:
            qkey = str(query).strip()
            with self._model_lock:
                if self._models is None:
                    return []
                qv = self._text_vec_cache.get(qkey)
                if qv is None:
                    qv = self._models.embed_text(query)
                    if len(self._text_vec_cache) >= 64:
                        self._text_vec_cache.clear()
                    self._text_vec_cache[qkey] = qv
        except Exception as e:
            self._log("语义查询失败：%s" % e)
            return []
        import numpy as np
        mat = cache["mat"]
        scores = mat @ qv
        if scores.size == 0:
            return []
        best = float(scores.max())
        cutoff = max(float(min_cos if min_cos is not None else _SEMANTIC_MIN_COS),
                     best * float(rel if rel is not None else _SEMANTIC_REL))
        idx = np.nonzero(scores >= cutoff)[0]
        if idx.size == 0:
            return []
        if top_k is not None and idx.size > top_k:
            part = idx[(scores[idx]).argsort()[::-1][:top_k]]
        else:
            part = idx[(scores[idx]).argsort()[::-1]]
        return [(cache["paths"][int(i)], float(scores[int(i)])) for i in part]

    # ---------- 人物 ----------
    def list_people(self):
        if not self._face_built_ok():
            return []
        people = []
        with self._conn() as c:
            rows = c.execute(
                "SELECT id, name, face_count, cover_face_id, updated FROM ai_people "
                "WHERE face_count>0 ORDER BY face_count DESC, id ASC"
            ).fetchall()
            for pid, name, cnt, cover_fid, updated in rows:
                cover_path = ""
                if cover_fid:
                    r = c.execute("SELECT path FROM ai_faces WHERE id=?", (int(cover_fid),)).fetchone()
                    if r:
                        cover_path = r[0]
                if not cover_path:
                    r = c.execute("SELECT path FROM ai_faces WHERE person_id=? LIMIT 1", (int(pid),)).fetchone()
                    if r:
                        cover_path = r[0]
                cover_id = ""
                try:
                    cover_id = self._fid_fn(cover_path) if cover_path else ""
                except Exception:
                    cover_id = ""
                people.append({
                    "id": int(pid), "name": name or "", "count": int(cnt or 0),
                    "coverId": cover_id, "coverPath": cover_path, "updated": updated or "",
                })
        return people

    def rename_person(self, pid, name):
        name = str(name or "").strip()[:40]
        with self._conn() as c:
            c.execute("UPDATE ai_people SET name=?, updated=? WHERE id=?", (name, _now_iso(), int(pid)))
            c.commit()
        return True

    # ---------- 混合搜索 ----------
    def invalidate_media_cache(self):
        with self._media_rows_lock:
            self._media_gen += 1
            # 保留上一份索引作为兜底立即响应搜索，同时标记过期触发后台重建
            self._media_rows_ts = 0.0

    @staticmethod
    def _make_file_index(rows):
        """把文件名/标签/备注/信息字段预先转小写拼好，搜索时只做子串判断。"""
        idx = []
        for p, x in rows.items():
            tags = x.get("tags") or []
            tags_low = [str(t).strip().lower() for t in tags]
            info_low = " ".join(
                str(x.get(k) or "") for k in ("cam", "lens", "place", "near", "ext")
            ).lower()
            idx.append((
                p,
                str(x.get("name") or "").lower(),
                str(x.get("rel") or "").lower(),
                tags_low,
                " ".join(tags_low),
                str(x.get("note") or "").lower(),
                info_low,
            ))
        return idx

    def _load_media_disk(self):
        try:
            with open(self._media_disk_path, "rb") as f:
                d = pickle.load(f)
            if not isinstance(d, dict) or d.get("ver") != 1:
                return None
            idx = d.get("index")
            if not isinstance(idx, list) or not idx:
                return None
            try:
                files = self._files_fn() or []
                present = {p for p in files
                           if os.path.splitext(p)[1].lower() in _AI_IMAGE_EXTS}
                idx = [e for e in idx
                       if isinstance(e, (tuple, list)) and len(e) == 7 and e[0] in present]
            except Exception:
                pass
            return idx if idx else None
        except Exception:
            return None

    def _save_media_disk(self, idx):
        try:
            tmp = self._media_disk_path + ".tmp"
            with open(tmp, "wb") as f:
                pickle.dump({"ver": 1, "index": idx}, f, protocol=4)
            os.replace(tmp, self._media_disk_path)
        except Exception:
            pass

    def _schedule_media_refresh_locked(self):
        if self._media_refreshing:
            return
        self._media_refreshing = True
        threading.Thread(
            target=self._media_refresh_worker, name="photowall-ai-media-build", daemon=True
        ).start()

    def _media_refresh_worker(self):
        try:
            while True:
                gen = self._media_gen
                try:
                    items = self._media_fn() or []
                except Exception as e:
                    with self._media_rows_lock:
                        self._media_refreshing = False
                    self._log("搜索媒体索引构建失败：%s" % e)
                    return
                out = {}
                for x in items:
                    if x.get("video"):
                        continue
                    p = x.get("path") or ""
                    if os.path.splitext(p)[1].lower() in _AI_IMAGE_EXTS:
                        out[p] = x
                idx = self._make_file_index(out)
                with self._media_rows_lock:
                    if gen != self._media_gen:
                        continue
                    self._media_rows_cache = out
                    self._file_index = idx
                    self._media_rows_ts = time.time()
                    self._media_refreshing = False
                self._save_media_disk(idx)
                return
        except Exception as e:
            with self._media_rows_lock:
                self._media_refreshing = False
            self._log("搜索媒体索引构建异常：%s" % e)

    def _media_rows(self):
        """/api/files?scope=all 全量组装可能耗时几秒到几十秒，搜索不能等它：
        优先用内存缓存；其次读上次落盘的索引；都没有就先用文件列表搭一个只含路径的
        兜底索引立即返回，标签/备注/相机等完整元数据都在后台线程补齐。"""
        now = time.time()
        with self._media_rows_lock:
            cached = self._media_rows_cache
            if cached is not None:
                if now - self._media_rows_ts < self._media_rows_ttl:
                    return cached
                self._schedule_media_refresh_locked()
                return cached
            if not self._media_disk_tried:
                self._media_disk_tried = True
                idx = self._load_media_disk()
                if idx:
                    rows = {e[0]: {"id": ""} for e in idx}
                    self._media_rows_cache = rows
                    self._file_index = idx
                    self._media_rows_ts = 0.0
                    self._schedule_media_refresh_locked()
                    return rows
            # 首次运行且无磁盘缓存：先用路径搭最小索引，完整元数据后台补
            try:
                files = self._files_fn() or []
            except Exception:
                files = []
            idx = []
            for p in files:
                if os.path.splitext(p)[1].lower() not in _AI_IMAGE_EXTS:
                    continue
                idx.append((
                    p,
                    os.path.basename(p).lower(),
                    str(p).replace("\\", "/").lower(),
                    [], "", "", "",
                ))
            rows = {e[0]: {"id": ""} for e in idx}
            self._media_rows_cache = rows
            self._file_index = idx
            self._media_rows_ts = 0.0
            self._schedule_media_refresh_locked()
            return rows

    @staticmethod
    def _field_match(text, terms):
        s = str(text or "").lower()
        return bool(s) and all(t in s for t in terms)

    def _file_matches(self, rows, q, qn, terms):
        """文件名 / 标签 / 备注 / 相机镜头 / 地点 / 目录的本地元数据匹配。"""
        out = {}
        if not qn:
            return out
        idx = self._file_index
        if idx is None:
            idx = self._make_file_index(rows)
            self._file_index = idx
        ql = q.lower()
        n_terms = len(terms)

        def has(s):
            if not s:
                return False
            if n_terms == 1:
                return terms[0] in s
            return all(t in s for t in terms)

        for p, name, rel, tags_low, tag_text, note, info_text in idx:
            badges = []
            score = 0.0
            if name and (terms[0] in name if n_terms == 1 else all(t in name for t in terms)):
                score = max(score, 0.99 if name == ql else 0.93)
                badges.append("文件名")
            elif rel and (terms[0] in rel if n_terms == 1 else all(t in rel for t in terms)):
                score = max(score, 0.82)
                badges.append("文件名")
            tag_hit = has(tag_text)
            exact_tag = (ql in tags_low) if tags_low else False
            if tag_hit:
                score = max(score, 0.96 if exact_tag else 0.90)
                badges.append("标签")
            if note and has(note):
                score = max(score, 0.84)
                if "标签" not in badges:
                    badges.append("标签")
            if info_text and has(info_text):
                score = max(score, 0.83)
                badges.append("信息")
            if badges:
                out[p] = {"score": score, "badges": badges}
        return out

    def _ocr_docs(self):
        """按索引版本缓存 OCR 文本的规范化文本；无新索引时不重复查库/去掉空白。"""
        ver = self._idx_version
        cache = self._ocr_cache
        if cache is not None and cache.get("ver") == ver:
            return cache["docs"]
        with self._conn() as c:
            rows = c.execute(
                "SELECT path, ocr_text FROM ai_items WHERE ocr_ok=1 AND ocr_text<>''"
            ).fetchall()
        docs = []
        for p, text in rows:
            tn = _norm_text(text)
            if tn:
                docs.append((p, tn, text))
        self._ocr_cache = {"ver": ver, "docs": docs}
        return docs

    def _ocr_matches(self, q, qn, terms):
        out = {}
        if not qn:
            return out
        multi = len(terms) > 1
        for p, tn, text in self._ocr_docs():
            hit = qn in tn
            if not hit and multi:
                hit = all(t in tn for t in terms)
            if not hit:
                continue
            # 12 字及以上正文质量分恒为 1.0，最终分值固定 0.90，跳过重复正则/分词
            if len(tn) >= 12:
                out[p] = {"score": 0.90, "badges": ["图中文字"]}
                continue
            sc = _ocr_search_score(text, qn, terms)
            if sc is not None:
                out[p] = {"score": sc, "badges": ["图中文字"]}
        return out

    def _person_generic(self, qn, scope, q):
        if scope == "people" and not qn:
            return "any"
        if qn in ("有人", "人物", "人像", "有人物", "含人", "人脸", "人"):
            return "any"
        if qn in ("无人", "没有人", "没人", "不含人"):
            return "none"
        return ""

    def _face_matches(self, q, qn, scope, limit):
        out = {}
        sql_limit = -1 if limit is None else int(limit)
        generic = self._person_generic(qn, scope, q)
        with self._conn() as c:
            if generic == "any":
                rows = c.execute(
                    "SELECT path, COUNT(*) AS n, MAX(det_score) AS s FROM ai_faces "
                    "GROUP BY path ORDER BY n DESC, s DESC LIMIT ?", (sql_limit,)
                ).fetchall()
                for p, n, s in rows:
                    out[p] = {"score": 0.80 + min(0.08, 0.01 * int(n or 1)), "badges": ["人物"]}
                return out
            if generic == "none":
                rows = c.execute(
                    "SELECT path FROM ai_items WHERE face_ok=1 AND face_count=0 "
                    "ORDER BY updated DESC LIMIT ?", (sql_limit,)
                ).fetchall()
                for (p,) in rows:
                    out[p] = {"score": 0.78, "badges": ["人物"]}
                return out
            if not qn:
                return out
            if not self._face_built_ok():
                return out
            people = c.execute("SELECT id, name FROM ai_people WHERE name<>''").fetchall()
            matched = []
            for pid, name in people:
                nm = _norm_text(name)
                if not nm:
                    continue
                if nm == qn or (len(nm) >= 2 and nm in qn) or (len(qn) >= 2 and qn in nm):
                    matched.append((int(pid), 0.94 if nm == qn else 0.90))
            # 未命名人物组在界面显示为「人物 3」，允许直接按这个临时名搜索
            m_anon = re.match(r"^人物(\d+)$", qn)
            if m_anon:
                pid = int(m_anon.group(1))
                if any(int(r[0]) == pid for r in c.execute("SELECT id FROM ai_people").fetchall()):
                    matched.append((pid, 0.94))
            if matched:
                ids = [m[0] for m in matched]
                best_score = max(m[1] for m in matched)
                qmarks = ",".join("?" * len(ids))
                rows = c.execute(
                    "SELECT DISTINCT f.path, MAX(f.det_score) FROM ai_faces f WHERE f.person_id IN (%s) "
                    "GROUP BY f.path ORDER BY MAX(f.det_score) DESC LIMIT ?" % qmarks,
                    (*ids, sql_limit),
                ).fetchall()
                for p, _s in rows:
                    out[p] = {"score": best_score, "badges": ["人物"]}
        return out

    def search(self, q, scope="all", limit=None):
        q = str(q or "").strip()
        scope = scope if scope in ("all", "files", "ocr", "visual", "people") else "all"
        if limit is not None:
            try:
                limit = max(1, min(_QUERY_LIMIT_MAX, int(limit)))
            except Exception:
                limit = None
        qn = _norm_text(q)
        terms = [t for t in (_norm_text(x) for x in q.split()) if t]
        rows = self._media_rows()
        merged = {}

        def add(path, score, badges, sem_cos=None):
            if path not in rows:
                return
            cur = merged.get(path)
            if cur is None:
                cur = {"score": float(score), "badges": list(badges)}
                merged[path] = cur
            else:
                cur["score"] = max(cur["score"], float(score))
                for b in badges:
                    if b not in cur["badges"]:
                        cur["badges"].append(b)
            if sem_cos is not None:
                cur["sem_cos"] = max(float(cur.get("sem_cos") or 0), float(sem_cos))

        partial = False
        # 1) 文件/标签/信息
        if scope in ("all", "files"):
            for p, r in self._file_matches(rows, q, qn, terms).items():
                add(p, r["score"], r["badges"])
        # 2) 图中文字
        if scope in ("all", "ocr") and qn:
            for p, r in self._ocr_matches(q, qn, terms).items():
                add(p, r["score"], r["badges"])
        # 3) 人物
        if scope in ("all", "people"):
            for p, r in self._face_matches(q, qn, scope, limit).items():
                add(p, r["score"], r["badges"])
        # 4) 开放语义：与精确命中共存时不收紧阈值，避免有 OCR/文件名命中时把真正的
        # 实拍画面匹配全部挤掉；结果无上限，语义候选也不再按 top_k 截断。
        if scope in ("all", "visual") and qn:
            sem = self.search_semantic(
                q, top_k=None,
                min_cos=_SEMANTIC_MIN_COS,
                rel=_SEMANTIC_REL,
            )
            if not sem and not (self._models is not None and self._counts()["clip_done"] > 0):
                partial = True
            for p, cos in sem:
                norm = 0.62 + min(0.17, max(0.0, (cos - _SEMANTIC_MIN_COS) * 1.35))
                add(p, norm, ["画面语义"], sem_cos=cos)
        # 多路命中给一点融合加分，但不超过精确匹配
        for v in merged.values():
            extra = min(0.04, 0.015 * max(0, len(v["badges"]) - 1))
            v["score"] = min(0.999, v["score"] + extra)
            order = {b: i for i, b in enumerate(_BADGE_ORDER)}
            v["badges"].sort(key=lambda b: order.get(b, 99))
        if scope == "all":
            # 精确/OCR 命中按原分排序；语义命中里优先个人拍摄照片，再按余弦排序。
            # 每 2 条精确命中穿插 1 条画面语义，避免实拍匹配被上百条文件名/OCR 挤到末尾。
            exact, visual = [], []
            for p, v in merged.items():
                if "画面语义" in v["badges"] and len(v["badges"]) == 1:
                    visual.append((p, v))
                else:
                    exact.append((p, v))
            exact.sort(key=lambda kv: (-kv[1]["score"], kv[0]))
            visual.sort(key=lambda kv: (
                0 if _is_personal_capture(kv[0]) else 1,
                -kv[1].get("sem_cos", kv[1]["score"]),
                kv[0],
            ))
            ordered = []
            i = j = 0
            while i < len(exact) or j < len(visual):
                for _ in range(2):
                    if i < len(exact):
                        ordered.append(exact[i])
                        i += 1
                if j < len(visual):
                    ordered.append(visual[j])
                    j += 1
        else:
            ordered = sorted(merged.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
        if limit is not None:
            ordered = ordered[:limit]
        results = []
        for p, v in ordered:
            x = rows.get(p) or {}
            results.append({
                "id": x.get("id") or (self._fid_fn(p) if self._fid_fn else ""),
                "score": round(v["score"], 4),
                "badges": v["badges"],
            })
        counts = self._counts()
        return {
            "ok": True, "q": q, "scope": scope, "results": results,
            "counts": counts, "partial": bool(partial and scope in ("all", "visual")),
            "model_ready": self._models is not None,
        }


# 供 tag_server 使用的轻量工具
def make_service(data_dir, files_fn, media_fn, fid_fn, log_fn=None, model_dir=None):
    return AISearchService(data_dir, files_fn, media_fn, fid_fn, log_fn=log_fn, model_dir=model_dir)
