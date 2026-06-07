#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
anima_webui.py - Anima 画像生成 ローカルWeb UI
-----------------------------------------------
ComfyUI(127.0.0.1:8188) を裏で叩いて生成する。標準ライブラリのみ + PIL(venv)。
起動: ComfyUIのvenv python で実行（Anima WebUI.bat）。ブラウザが自動で開く。
"""
import http.server, socketserver, json, os, re, time, random, shutil, threading, webbrowser, urllib.request, subprocess, base64
from urllib.parse import urlparse, parse_qs
from io import BytesIO

COMFY = "http://127.0.0.1:8188"
# === パスは本ファイル(Anima_Yofu)の位置から相対で自動検出 ===
# StabilityMatrix では ComfyUI は隣のフォルダ（Packages\ComfyUI）にある
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COMFY_DIR = os.path.normpath(os.path.join(BASE_DIR, "..", "ComfyUI"))
COMFY_PY = os.path.join(COMFY_DIR, "venv", "Scripts", "python.exe")
COMFY_OUT = os.path.join(COMFY_DIR, "output")
COMFY_INPUT = os.path.join(COMFY_DIR, "input")
CONTROLNET_DIR = os.path.join(COMFY_DIR, "models", "controlnet")

# config.json（任意・上書き用）: {"output_base": "...", "vae": "...", "clip": "...", "port": 7870}
CONFIG = {}
try:
    with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as _cf:
        CONFIG = json.load(_cf)
except Exception:
    CONFIG = {}
OUTBASE = CONFIG.get("output_base") or COMFY_OUT   # 既定は ComfyUI\output
VAE_DEFAULT = CONFIG.get("vae") or "Qwen_Image-VAE.safetensors"
CLIP_DEFAULT = CONFIG.get("clip") or "qwen_3_06b_base.safetensors"
# 翻訳（OpenAI互換 /chat/completions）: base_url/model/key は config.json で差し替え可
TRANSLATE_BASE_URL = (CONFIG.get("translate_base_url") or "https://api.openai.com/v1").rstrip("/")
TRANSLATE_MODEL = CONFIG.get("translate_model") or "gpt-4o-mini"
TRANSLATE_API_KEY = CONFIG.get("translate_api_key") or os.environ.get("OPENAI_API_KEY", "")
PORT = int(CONFIG.get("port") or 7870)
WILDCARD_DIR = CONFIG.get("wildcard_dir") or os.path.join(BASE_DIR, "wildcards")

# === 永続設定（settingタブ）: 出力先・連番後のファイル名規則 ===
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.json")
SETTINGS = {"output_base": OUTBASE, "filename_mode": "none", "filename_text": "", "prompt_chars": 40}
try:
    with open(SETTINGS_FILE, encoding="utf-8") as _sf:
        _sd = json.load(_sf)
        for _k in list(SETTINGS):
            if _k in _sd and _sd[_k] is not None:
                SETTINGS[_k] = _sd[_k]
except Exception:
    pass


def out_base():
    return SETTINGS.get("output_base") or OUTBASE


def save_settings(d):
    for k in ("output_base", "filename_mode", "filename_text", "prompt_chars"):
        if k in d and d[k] is not None:
            SETTINGS[k] = d[k]
    if not SETTINGS.get("output_base"):
        SETTINGS["output_base"] = OUTBASE
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(SETTINGS, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _sanitize_fn(s):
    s = re.sub(r'[\\/:*?"<>|\r\n,]+', " ", s or "")
    s = re.sub(r"\s+", "_", s.strip())
    return s[:80]


def filename_suffix(p):
    ud = (p.get("desc") or "").strip()
    if ud:
        return _sanitize_fn(ud)
    mode = SETTINGS.get("filename_mode", "none")
    if mode == "prompt":
        n = int(SETTINGS.get("prompt_chars") or 40)
        return _sanitize_fn((p.get("prompt") or "")[:n])
    if mode == "fixed":
        return _sanitize_fn(SETTINGS.get("filename_text") or "")
    return ""

try:
    from PIL import Image
except Exception:
    Image = None


# === danbooru タグ補完（tagcomplete形式CSV: name,category,count,"aliases"） ===
TAGS_CSV = CONFIG.get("tags_csv") or os.path.join(BASE_DIR, "tags", "danbooru.csv")
TAGS = []  # [(name, category, count, [aliases...])] 投稿数降順


def _load_tags():
    global TAGS
    import csv
    out = []
    try:
        with open(TAGS_CSV, encoding="utf-8") as f:
            for row in csv.reader(f):
                if not row or not row[0].strip():
                    continue
                name = row[0].strip()
                cat = int(row[1]) if len(row) > 1 and row[1].strip().lstrip("-").isdigit() else 0
                cnt = int(row[2]) if len(row) > 2 and row[2].strip().isdigit() else 0
                aliases = [a.strip() for a in row[3].split(",")] if len(row) > 3 and row[3].strip() else []
                out.append((name, cat, cnt, [a for a in aliases if a]))
    except FileNotFoundError:
        print("[tags] CSVなし: " + TAGS_CSV + "（タグ補完は無効）")
    except Exception as e:
        print("[tags] 読込失敗: " + str(e))
    out.sort(key=lambda t: -t[2])
    TAGS = out
    if TAGS:
        print("[tags] %d tags loaded" % len(TAGS))


def search_tags(qstr, limit=20):
    qn = (qstr or "").strip().lower().replace(" ", "_").lstrip("@")
    if not qn:
        return []
    res = []
    for name, cat, cnt, aliases in TAGS:
        if name.lower().startswith(qn):
            res.append((name, cat, cnt, name))
        else:
            for a in aliases:
                if a.lower().startswith(qn):
                    res.append((name, cat, cnt, a)); break
        if len(res) >= limit:
            break
    return res


_load_tags()


# === Anima 辞典（日本語訳つきタグ辞書: TagFinder / 大辞典検索） ===
# 形式: [{"t": danbooruタグ, "j": 日本語訳, "p": post_count, "c": category}]
DICT_JSON = CONFIG.get("dict_json") or os.path.join(BASE_DIR, "tags", "anima_dict.json")
DICT = []


def _load_dict():
    global DICT
    try:
        with open(DICT_JSON, encoding="utf-8") as f:
            DICT = json.load(f)
        DICT.sort(key=lambda e: -int(e.get("p") or 0))
        print("[dict] %d entries loaded" % len(DICT))
    except FileNotFoundError:
        print("[dict] なし: " + DICT_JSON + "（TagFinder/大辞典は無効）")
    except Exception as e:
        print("[dict] 読込失敗: " + str(e))


_load_dict()


def search_dict(qstr, limit=60):
    """日本語(j)・英語(t)どちらでも前方一致優先→部分一致でタグ検索（post_count降順）。"""
    q = (qstr or "").strip().lower()
    if not q:
        return []
    qu = q.replace(" ", "_")
    prefix, contains = [], []
    for e in DICT:
        t = (e.get("t") or "").lower()
        j = e.get("j") or ""
        if t.startswith(qu) or j.startswith(qstr.strip()):
            prefix.append(e)
        elif qu in t or q in j.lower():
            contains.append(e)
        if len(prefix) >= limit:
            break
    return (prefix + contains)[:limit]


def translate_text(text, mode="tag"):
    """OpenAI互換APIで日本語→英語。mode=tag: danbooruタグ列 / natural: 自然文。"""
    text = (text or "").strip()
    if not text:
        return ""
    if not TRANSLATE_API_KEY:
        raise RuntimeError("翻訳APIキー未設定（config.json の translate_api_key を設定）")
    if mode == "tag":
        sys_p = ("You convert Japanese image descriptions into English Danbooru-style tags. "
                 "Output ONLY comma-separated lowercase tags (use underscores for multi-word tags). "
                 "No sentences, no explanations, no numbering.")
    else:
        sys_p = ("Translate the Japanese text into natural English suitable as an image-generation prompt. "
                 "Output only the English text, nothing else.")
    body = json.dumps({
        "model": TRANSLATE_MODEL,
        "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": text}],
        "temperature": 0.3,
    }).encode("utf-8")
    req = urllib.request.Request(
        TRANSLATE_BASE_URL + "/chat/completions", data=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + TRANSLATE_API_KEY})
    r = json.loads(urllib.request.urlopen(req, timeout=60).read().decode("utf-8"))
    return (r["choices"][0]["message"]["content"] or "").strip()


def _load_wildcard(name):
    """wildcards/<name>.txt の有効行（# コメント・空行を除く）。サブフォルダは / 区切り。"""
    safe = name.strip().replace("\\", "/")
    parts = [s for s in safe.split("/") if s not in ("", ".", "..")]
    if not parts:
        return []
    path = os.path.join(WILDCARD_DIR, *parts) + ".txt"
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8-sig") as f:
            return [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    except Exception:
        return []


def resolve_wildcards(text, depth=0):
    """__name__（wildcardsファイルからランダム1行）と {a|b|c}（インライン選択）を展開。ネスト対応。"""
    if not text or depth > 12:
        return text
    before = text
    text = re.sub(r"\{([^{}]*)\}",
                  lambda m: random.choice(m.group(1).split("|")) if m.group(1) else "",
                  text)
    text = re.sub(r"__([^\s{}]+?)__",
                  lambda m: (lambda L: random.choice(L) if L else m.group(0))(_load_wildcard(m.group(1))),
                  text)
    return resolve_wildcards(text, depth + 1) if text != before else text


def list_wildcard_names():
    out = []
    if os.path.isdir(WILDCARD_DIR):
        for root, _, files in os.walk(WILDCARD_DIR):
            for f in files:
                if f.lower().endswith(".txt") and f.lower() != "readme.txt":
                    rel = os.path.relpath(os.path.join(root, f), WILDCARD_DIR)
                    out.append(rel[:-4].replace("\\", "/"))
    return sorted(out)


def _wildcard_path(name):
    safe = (name or "").strip().replace("\\", "/")
    parts = [s for s in safe.split("/") if s not in ("", ".", "..")]
    if not parts:
        return None
    path = os.path.join(WILDCARD_DIR, *parts) + ".txt"
    if not os.path.abspath(path).startswith(os.path.abspath(WILDCARD_DIR)):
        return None
    return path


def read_wildcard_text(name):
    path = _wildcard_path(name)
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = [ln.rstrip("\r\n") for ln in f]
        return "\n".join(ln for ln in lines if not ln.lstrip().startswith("#"))
    except Exception:
        return ""


def save_wildcard_text(name, content):
    path = _wildcard_path(name)
    if not path:
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content if content is not None else "")
        return True
    except Exception:
        return False


def _opts(info, node, field):
    try:
        ni = info[node]["input"]
        for sect in ("required", "optional"):
            if sect in ni and field in ni[sect]:
                fld = ni[sect][field]
                v = fld[0]
                if isinstance(v, list):
                    return v
                if v == "COMBO" and len(fld) > 1 and isinstance(fld[1], dict):
                    return fld[1].get("options") or []
    except Exception:
        pass
    return []


def comfy_lists():
    """ComfyUIの object_info から利用可能なモデル等を取得（環境非依存・ポータブル）。"""
    try:
        info = comfy_get("/object_info")
    except Exception:
        return {}
    return {
        "models": _opts(info, "UNETLoader", "unet_name"),
        "loras": _opts(info, "LoraLoader", "lora_name"),
        "controlnets": _opts(info, "AnimaLLLiteApply", "lllite_name"),
        "vaes": _opts(info, "VAELoader", "vae_name"),
        "clips": _opts(info, "CLIPLoader", "clip_name"),
        "samplers": _opts(info, "KSampler", "sampler_name"),
        "schedulers": _opts(info, "KSampler", "scheduler"),
        "upscalers": _opts(info, "UpscaleModelLoader", "model_name"),
        "adetailers": _opts(info, "UltralyticsDetectorProvider", "model_name"),
    }


def _pick(options, *keywords):
    for o in options:
        lo = o.lower()
        if all(k in lo for k in keywords):
            return o
    return options[0] if options else ""


def date_dir():
    d = os.path.join(out_base(), time.strftime("%Y-%m-%d") + "_Anima")
    os.makedirs(d, exist_ok=True)
    return d


def next_seq(d):
    mx = 0
    if os.path.isdir(d):
        for f in os.listdir(d):
            m = re.match(r"^(\d+)_", f)
            if not m:
                m = re.match(r"^(\d+)\.(?:png|jpe?g)$", f)
            if m:
                n = int(m.group(1))
                if n > mx:
                    mx = n
    return "%05d" % (mx + 1)


def build_graph(p):
    p["prompt"] = resolve_wildcards(p.get("prompt", ""))
    p["negative"] = resolve_wildcards(p.get("negative", ""))
    seed = int(p.get("seed", -1))
    if seed < 0:
        seed = random.randint(1, 2147483646)
    g = {
        "44": {"inputs": {"unet_name": p["model"], "weight_dtype": "default"}, "class_type": "UNETLoader"},
        "45": {"inputs": {"clip_name": p.get("clip") or CLIP_DEFAULT, "type": "stable_diffusion", "device": "default"}, "class_type": "CLIPLoader"},
        "15": {"inputs": {"vae_name": p.get("vae") or VAE_DEFAULT}, "class_type": "VAELoader"},
        "11": {"inputs": {"text": p["prompt"], "clip": ["45", 0]}, "class_type": "CLIPTextEncode"},
        "12": {"inputs": {"text": p["negative"], "clip": ["45", 0]}, "class_type": "CLIPTextEncode"},
        "28": {"inputs": {"width": int(p["width"]), "height": int(p["height"]), "batch_size": int(p.get("batch_size", 1))}, "class_type": "EmptyLatentImage"},
        "19": {"inputs": {"seed": seed, "steps": int(p["steps"]), "cfg": float(p["cfg"]),
                          "sampler_name": p["sampler"], "scheduler": p["scheduler"], "denoise": 1.0,
                          "model": ["44", 0], "positive": ["11", 0], "negative": ["12", 0], "latent_image": ["28", 0]}, "class_type": "KSampler"},
        "8":  {"inputs": {"samples": ["19", 0], "vae": ["15", 0]}, "class_type": "VAEDecode"},
        "9":  {"inputs": {"filename_prefix": p["prefix"], "images": ["8", 0]}, "class_type": "SaveImage"},
    }
    prev_m, prev_c, nid = ["44", 0], ["45", 0], 50
    for lo in p.get("loras", []):
        name = (lo.get("name") or "").strip()
        if not name:
            continue
        k = str(nid)
        s = float(lo.get("strength", 1.0))
        g[k] = {"inputs": {"lora_name": name, "strength_model": s, "strength_clip": s,
                           "model": prev_m, "clip": prev_c}, "class_type": "LoraLoader"}
        prev_m, prev_c, nid = [k, 0], [k, 1], nid + 1
    # NegPiP（プロンプト内のマイナス強度 (tag:-1.3) を有効化。model と clip の両方を patch。要 ComfyUI-ppm）
    if p.get("negpip"):
        g["46"] = {"inputs": {"model": prev_m, "clip": prev_c}, "class_type": "CLIPNegPip"}
        prev_m, prev_c = ["46", 0], ["46", 1]
    # Shift (ModelSamplingSD3) ※ shift>0 のときだけ適用（Forge相当）
    try:
        shift = float(p.get("shift") or 0)
    except Exception:
        shift = 0.0
    if shift and shift > 0:
        g["60"] = {"inputs": {"model": prev_m, "shift": shift}, "class_type": "ModelSamplingAuraFlow"}
        prev_m = ["60", 0]
    # Inpaint（LLLite 4ch・画像+マスク+img2img）優先。なければ ControlNet-LLLite（anytest相当）
    inpaint = p.get("inpaint") or {}
    ctrl = p.get("control") or {}
    if inpaint.get("enable") and inpaint.get("source_file") and inpaint.get("mask_file") and inpaint.get("weight"):
        g["72"] = {"inputs": {"image": inpaint["source_file"]}, "class_type": "LoadImage"}
        g["73"] = {"inputs": {"image": inpaint["mask_file"]}, "class_type": "LoadImage"}
        g["74"] = {"inputs": {"image": ["73", 0], "channel": "red"}, "class_type": "ImageToMask"}
        g["75"] = {"inputs": {"pixels": ["72", 0], "vae": ["15", 0]}, "class_type": "VAEEncode"}
        g["76"] = {"inputs": {"samples": ["75", 0], "mask": ["74", 0]}, "class_type": "SetLatentNoiseMask"}
        g["77"] = {"inputs": {"model": prev_m, "lllite_name": inpaint["weight"], "image": ["72", 0], "mask": ["74", 0],
                              "strength": float(inpaint.get("strength", 1.0)),
                              "start_percent": float(inpaint.get("start", 0.0)),
                              "end_percent": float(inpaint.get("end", 1.0)),
                              "preserve_wrapper": True}, "class_type": "AnimaLLLiteApply"}
        prev_m = ["77", 0]
        g["19"]["inputs"]["latent_image"] = ["76", 0]
        g["19"]["inputs"]["denoise"] = float(inpaint.get("denoise", 1.0))
        if "28" in g:
            del g["28"]
    elif ctrl.get("enable") and ctrl.get("file") and ctrl.get("weight"):
        g["70"] = {"inputs": {"image": ctrl["file"]}, "class_type": "LoadImage"}
        g["71"] = {"inputs": {"model": prev_m, "lllite_name": ctrl["weight"], "image": ["70", 0],
                              "strength": float(ctrl.get("strength", 1.0)),
                              "start_percent": float(ctrl.get("start", 0.0)),
                              "end_percent": float(ctrl.get("end", 1.0)),
                              "preserve_wrapper": True}, "class_type": "AnimaLLLiteApply"}
        prev_m = ["71", 0]
    g["19"]["inputs"]["model"] = prev_m
    g["11"]["inputs"]["clip"] = prev_c
    g["12"]["inputs"]["clip"] = prev_c

    # Hires.fix（2パス・ComfyUIコアノードのみ。inpaint時は無効）
    hr = p.get("hires") or {}
    if hr.get("enable") and not ((p.get("inpaint") or {}).get("enable")):
        up = hr.get("upscaler") or "latent:bislerp"
        by = float(hr.get("upscale_by") or 1.5)
        hsteps = int(float(hr.get("steps") or 0)) or int(p.get("steps", 30))
        hden = float(hr.get("denoise") or 0.5)
        if str(up).startswith("latent:"):
            method = up.split(":", 1)[1] or "bislerp"
            g["80"] = {"inputs": {"samples": ["19", 0], "upscale_method": method, "scale_by": by}, "class_type": "LatentUpscaleBy"}
            up_latent = ["80", 0]
        else:
            bw, bh = int(p.get("width", 896)), int(p.get("height", 1152))
            tw, th = round(bw * by / 8) * 8, round(bh * by / 8) * 8
            g["82"] = {"inputs": {"samples": ["19", 0], "vae": ["15", 0]}, "class_type": "VAEDecode"}
            g["83"] = {"inputs": {"model_name": up}, "class_type": "UpscaleModelLoader"}
            g["84"] = {"inputs": {"upscale_model": ["83", 0], "image": ["82", 0]}, "class_type": "ImageUpscaleWithModel"}
            g["85"] = {"inputs": {"image": ["84", 0], "width": tw, "height": th, "upscale_method": "lanczos", "crop": "disabled"}, "class_type": "ImageScale"}
            g["86"] = {"inputs": {"pixels": ["85", 0], "vae": ["15", 0]}, "class_type": "VAEEncode"}
            up_latent = ["86", 0]
        g["81"] = {"inputs": {"seed": seed, "steps": hsteps, "cfg": float(p.get("cfg", 4.0)),
                              "sampler_name": p.get("sampler", "er_sde"), "scheduler": p.get("scheduler", "simple"),
                              "denoise": hden, "model": prev_m,
                              "positive": ["11", 0], "negative": ["12", 0], "latent_image": up_latent},
                   "class_type": "KSampler"}
        g["8"]["inputs"]["samples"] = ["81", 0]

    # ADetailer（Impact Pack FaceDetailer）顔自動検出→部分再生成。inpaint時は無効
    ad = p.get("adetailer") or {}
    if ad.get("enable") and ad.get("model") and not ((p.get("inpaint") or {}).get("enable")):
        ad_steps = int(float(ad.get("steps") or 0)) or int(p.get("steps", 30))
        ad_den = float(ad.get("denoise") or 0.4)
        ad_thr = float(ad.get("threshold") or 0.5)
        g["90"] = {"inputs": {"model_name": ad["model"]}, "class_type": "UltralyticsDetectorProvider"}
        g["91"] = {"inputs": {
            "image": g["9"]["inputs"]["images"], "model": prev_m, "clip": prev_c, "vae": ["15", 0],
            "positive": ["11", 0], "negative": ["12", 0], "bbox_detector": ["90", 0],
            "guide_size": 512.0, "guide_size_for": True, "max_size": 1024.0,
            "seed": seed, "steps": ad_steps, "cfg": float(p.get("cfg", 4.0)),
            "sampler_name": p.get("sampler", "er_sde"), "scheduler": p.get("scheduler", "simple"),
            "denoise": ad_den, "feather": 5, "noise_mask": True, "force_inpaint": True,
            "bbox_threshold": ad_thr, "bbox_dilation": 10, "bbox_crop_factor": 3.0,
            "sam_detection_hint": "center-1", "sam_dilation": 0, "sam_threshold": 0.93,
            "sam_bbox_expansion": 0, "sam_mask_hint_threshold": 0.7, "sam_mask_hint_use_negative": "False",
            "drop_size": 10, "wildcard": ad.get("prompt") or "", "cycle": 1},
            "class_type": "FaceDetailer"}
        g["9"]["inputs"]["images"] = ["91", 0]
    return g, seed


def comfy_post(path, data):
    req = urllib.request.Request(COMFY + path, data=json.dumps(data).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))


def comfy_get(path):
    return json.loads(urllib.request.urlopen(COMFY + path, timeout=30).read().decode("utf-8"))


def comfy_running():
    try:
        urllib.request.urlopen(COMFY + "/system_stats", timeout=3)
        return True
    except Exception:
        return False


def ensure_comfy():
    """ComfyUIが起動済みなら再利用、落ちていればヘッドレス起動して待機。
    子プロセスは親コンソールを継承するのでComfyUIのログがcmdに表示される。"""
    print("=" * 56)
    if comfy_running():
        print("[ComfyUI] 既に起動中 -> 再利用します (8188)")
        print("=" * 56)
        return True
    if not os.path.isfile(COMFY_PY):
        print("[ComfyUI] venv python が見つかりません: " + COMFY_PY)
        print("[ComfyUI] 手動でComfyUIを起動してください。")
        return False
    print("[ComfyUI] 起動していません。ヘッドレスで起動します...")
    print("[ComfyUI] (以下、ComfyUI本体のログ↓)")
    print("-" * 56)
    # stdout/stderr を継承 = このcmdにComfyUIのログがそのまま出る
    subprocess.Popen([COMFY_PY, "-s", os.path.join(COMFY_DIR, "main.py"), "--port", "8188"],
                     cwd=COMFY_DIR)
    for i in range(120):
        time.sleep(2)
        if comfy_running():
            print("-" * 56)
            print("[ComfyUI] 起動完了 (~%ds)  http://127.0.0.1:8188" % (i * 2))
            print("=" * 56)
            return True
    print("[ComfyUI] 起動がタイムアウトしました。ログを確認してください。")
    return False


def poll_prompt(pid):
    saved = []
    for _ in range(360):
        time.sleep(1)
        h = comfy_get("/history/" + pid)
        e = h.get(pid)
        if not e:
            continue
        st = e.get("status", {})
        if st.get("status_str") == "error":
            raise RuntimeError("ComfyUI error: " + json.dumps(st)[:500])
        if st.get("status_str") == "success" or st.get("completed"):
            for nid, outp in e.get("outputs", {}).items():
                for im in outp.get("images", []):
                    saved.append(os.path.join(COMFY_OUT, im.get("subfolder", ""), im["filename"]))
            break
    if not saved:
        raise RuntimeError("Timeout / no output")
    return saved


def save_as_jpg(src, dst, quality=95):
    """ComfyUI出力PNG(prompt メタ入り)を JPEG に変換し、prompt JSON を comment へ埋め込む。"""
    im = Image.open(src)
    prompt = im.text.get("prompt", "") if hasattr(im, "text") else ""
    im.convert("RGB").save(dst, "JPEG", quality=quality,
                           comment=(prompt or "").encode("utf-8"))


def generate(p):
    d = date_dir()
    ud = (p.get("desc") or "").strip()
    bc = max(1, int(p.get("batch_count", 1) or 1))
    ext = "jpg" if str(p.get("format", "png")).lower() in ("jpg", "jpeg") else "png"
    results, seed_used = [], None
    try:
        base_seed = int(p.get("seed", -1))
    except Exception:
        base_seed = -1
    for i in range(bc):
        # バッチ各回でシードを変える（固定シードは +i、-1 は毎回ランダム）。
        # 同一グラフだと ComfyUI がキャッシュ(0.00s)を返して再保存せず、既に移動済みの
        # ファイルを探して FileNotFound になるのを防ぐ（Batch Count≥2＋固定Seed 対策）。
        p["seed"] = (base_seed + i) if base_seed >= 0 else random.randint(1, 2147483646)
        g, seed = build_graph(p)
        seed_used = seed
        resp = comfy_post("/prompt", {"prompt": g, "client_id": "anima_webui"})
        for src in poll_prompt(resp["prompt_id"]):
            seq = next_seq(d)
            suffix = filename_suffix(p)
            fn = (seq + "_" + suffix + "." + ext) if suffix else (seq + "." + ext)
            dst = os.path.join(d, fn)
            if ext == "jpg" and Image is not None:
                save_as_jpg(src, dst)
                try:
                    os.remove(src)
                except Exception:
                    pass
            else:
                shutil.move(src, dst)
            results.append(dst)
    return results, seed_used


def prepare_params(p):
    """control/inpaint の base64 画像を input に保存し prefix を付与（生成前処理）。"""
    ctrl = p.get("control") or {}
    if ctrl.get("enable") and ctrl.get("image_b64"):
        b = ctrl["image_b64"]
        if "," in b:
            b = b.split(",", 1)[1]
        os.makedirs(COMFY_INPUT, exist_ok=True)
        fn = "anima_ctrl_%d.png" % random.randint(1, 1_000_000)
        with open(os.path.join(COMFY_INPUT, fn), "wb") as fh:
            fh.write(base64.b64decode(b))
        ctrl["file"] = fn
        ctrl.pop("image_b64", None)
        p["control"] = ctrl
    inp = p.get("inpaint") or {}
    if inp.get("enable") and inp.get("source_b64") and inp.get("mask_b64"):
        os.makedirs(COMFY_INPUT, exist_ok=True)
        rid = random.randint(1, 1_000_000)

        def _save_b64(b, fn2):
            if "," in b:
                b = b.split(",", 1)[1]
            with open(os.path.join(COMFY_INPUT, fn2), "wb") as fh:
                fh.write(base64.b64decode(b))
        sfn, mfn = "anima_ip_src_%d.png" % rid, "anima_ip_mask_%d.png" % rid
        _save_b64(inp["source_b64"], sfn)
        _save_b64(inp["mask_b64"], mfn)
        inp["source_file"], inp["mask_file"] = sfn, mfn
        inp.pop("source_b64", None)
        inp.pop("mask_b64", None)
        p["inpaint"] = inp
    p["prefix"] = "Anima/web_%d" % random.randint(1, 1_000_000)
    return p


# === ジョブキュー（Enqueue → 順次処理）===
QJOBS = []
QLOCK = threading.Lock()
QEVENT = threading.Event()
QPAUSED = {"v": False}
QCOUNTER = {"v": 0}


def enqueue_job(p):
    with QLOCK:
        QCOUNTER["v"] += 1
        jid = time.strftime("%H%M%S") + "-%03d" % QCOUNTER["v"]
        job = {"id": jid, "type": "inpaint" if (p.get("inpaint") or {}).get("enable") else "txt2img",
               "status": "pending", "params": p, "prompt": p.get("prompt", ""),
               "negative": p.get("negative", ""), "model": p.get("model", ""),
               "images": [], "seed": None, "error": "", "ts": time.time()}
        QJOBS.append(job)
    QEVENT.set()
    return jid


def queue_summary():
    with QLOCK:
        jobs = [{"id": j["id"], "type": j["type"], "status": j["status"], "prompt": j["prompt"],
                 "negative": j["negative"], "model": j["model"], "seed": j["seed"], "error": j["error"],
                 "image": (os.path.basename(j["images"][-1]) if j["images"] else "")} for j in QJOBS]
    return {"paused": QPAUSED["v"], "jobs": jobs}


def find_job(jid):
    with QLOCK:
        for j in QJOBS:
            if j["id"] == jid:
                return {"id": j["id"], "status": j["status"], "images": j["images"],
                        "seed": j["seed"], "error": j["error"]}
    return {}


def queue_action(action, jid=None):
    with QLOCK:
        if action == "pause":
            QPAUSED["v"] = True
        elif action == "resume":
            QPAUSED["v"] = False
        elif action == "clear":
            QJOBS[:] = [j for j in QJOBS if j["status"] == "running"]
        elif action == "clear_done":
            QJOBS[:] = [j for j in QJOBS if j["status"] not in ("done", "error")]
        elif action == "delete" and jid:
            QJOBS[:] = [j for j in QJOBS if not (j["id"] == jid and j["status"] != "running")]
    if action == "resume":
        QEVENT.set()


def _queue_worker():
    while True:
        QEVENT.wait(timeout=1.0)
        QEVENT.clear()
        while True:
            job = None
            with QLOCK:
                if not QPAUSED["v"]:
                    for j in QJOBS:
                        if j["status"] == "pending":
                            j["status"] = "running"
                            job = j
                            break
            if job is None:
                break
            try:
                imgs, seed = generate(job["params"])
                with QLOCK:
                    job["status"], job["images"], job["seed"] = "done", imgs, seed
            except Exception as e:
                with QLOCK:
                    job["status"], job["error"] = "error", str(e)


def read_meta(path):
    if Image is None:
        return {}
    return _meta_from_image(Image.open(path))


def _meta_from_image(im):
    out = {}
    meta = dict(im.text) if hasattr(im, "text") else {}
    if "prompt" not in meta:
        c = im.info.get("comment")          # JPEG: prompt JSON を comment に格納している
        if isinstance(c, bytes):
            c = c.decode("utf-8", "ignore")
        if c:
            meta["prompt"] = c
    if "prompt" not in meta:
        return out
    try:
        g = json.loads(meta["prompt"])
    except Exception:
        return out
    for nid, node in g.items():
        if node.get("class_type") == "KSampler":
            ins = node["inputs"]
            out.update(seed=ins.get("seed"), steps=ins.get("steps"), cfg=ins.get("cfg"),
                       sampler=ins.get("sampler_name"), scheduler=ins.get("scheduler"))
            def txt(link):
                if isinstance(link, list) and str(link[0]) in g:
                    n = g[str(link[0])]
                    if n.get("class_type") == "CLIPTextEncode":
                        return n["inputs"].get("text", "")
                return ""
            out["prompt"] = txt(ins.get("positive"))
            out["negative"] = txt(ins.get("negative"))
    for nid, node in g.items():
        ct = node.get("class_type")
        if ct == "EmptyLatentImage":
            out["width"] = node["inputs"].get("width"); out["height"] = node["inputs"].get("height")
        elif ct == "UNETLoader":
            out["model"] = node["inputs"].get("unet_name")
        elif ct == "ModelSamplingAuraFlow":
            out["shift"] = node["inputs"].get("shift")
    loras = []
    for nid, node in g.items():
        if node.get("class_type") == "LoraLoader":
            try: k = int(nid)
            except Exception: k = 9999
            loras.append((k, node["inputs"].get("lora_name"), node["inputs"].get("strength_model")))
    loras.sort(key=lambda x: x[0])
    out["loras"] = [{"name": n, "strength": s} for _, n, s in loras]
    return out


def recent_images(limit=24):
    d = date_dir()
    files = [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith((".png", ".jpg", ".jpeg"))]
    files.sort(key=lambda f: os.path.getmtime(f), reverse=True)
    return files[:limit]


HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Anima 画像生成</title>
<style>
  :root{ --bg:#f4f5f7; --card:#fff; --line:#e3e6ea; --txt:#2b2f36; --muted:#8a909a; --accent:#f0883e; --accent2:#ffb072; --blue:#3b82f6; }
  *{ box-sizing:border-box; }
  body{ margin:0; font-family:"Yu Gothic UI","Segoe UI",sans-serif; background:var(--bg); color:var(--txt); font-size:13px; }
  .topbar{ display:flex; gap:18px; align-items:center; padding:10px 16px; background:var(--card); border-bottom:1px solid var(--line); flex-wrap:wrap; }
  .topbar .title{ font-weight:700; font-size:15px; color:var(--accent); }
  .field{ display:flex; flex-direction:column; gap:2px; }
  .field label{ font-size:11px; color:var(--muted); }
  select,input,textarea{ font:inherit; color:var(--txt); background:#fff; border:1px solid var(--line); border-radius:7px; padding:6px 8px; outline:none; }
  select:focus,input:focus,textarea:focus{ border-color:var(--blue); }
  .tabs{ display:flex; gap:6px; padding:8px 16px 0; }
  .tab{ padding:6px 14px; border-radius:8px 8px 0 0; color:var(--muted); cursor:default; }
  .tab.active{ background:var(--card); color:var(--txt); border:1px solid var(--line); border-bottom:none; font-weight:600; }
  .wrap{ display:grid; grid-template-columns: 1fr 40%; gap:14px; padding:14px 16px; align-items:start; }
  .card{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px; margin-bottom:12px; }
  .card h3{ margin:0 0 8px; font-size:12px; color:var(--muted); font-weight:600; }
  textarea{ width:100%; resize:vertical; }
  #prompt{ min-height:92px; overflow:hidden; } #negative{ min-height:70px; overflow:hidden; }
  .promptbox{ position:relative; }
  .counter{ position:absolute; right:8px; top:6px; font-size:11px; color:var(--muted); }
  .genbtn{ width:100%; padding:16px; font-size:16px; font-weight:700; color:#fff; border:none; border-radius:10px;
           background:linear-gradient(180deg,var(--accent2),var(--accent)); cursor:pointer; box-shadow:0 2px 6px rgba(240,136,62,.4); }
  .genbtn:disabled{ opacity:.6; cursor:wait; }
  .row{ display:flex; gap:12px; align-items:center; margin:8px 0; }
  .row > .field{ flex:1; }
  .sliderrow{ display:grid; grid-template-columns: 90px 1fr 78px; gap:10px; align-items:center; margin:7px 0; }
  .sliderrow label{ color:var(--muted); }
  input[type=range]{ width:100%; accent-color:var(--blue); }
  .num{ text-align:right; }
  .lorarow{ display:grid; grid-template-columns: 1fr 70px 28px; gap:8px; margin:6px 0; }
  .smallbtn{ border:1px solid var(--line); background:#fff; border-radius:7px; cursor:pointer; padding:4px 8px; }
  #preview{ width:100%; height:560px; background:#fafbfc; border:1px solid var(--line); border-radius:10px; display:flex; align-items:center; justify-content:center; overflow:hidden; }
  #preview img, #png-preview img{ max-width:100%; max-height:100%; object-fit:contain; }
  .recent{ display:flex; gap:6px; flex-wrap:wrap; margin-top:10px; }
  .recent img{ width:66px; height:84px; object-fit:cover; border:1px solid var(--line); border-radius:6px; cursor:pointer; }
  .status{ font-size:12px; color:var(--muted); margin-top:8px; min-height:18px; }
  .status.busy{ color:var(--accent); } .status.err{ color:#e23b3b; } .status.ok{ color:#2e9e54; }
  .tab{ cursor:pointer; }
  #dropzone{ border:2px dashed var(--line); border-radius:10px; padding:60px 16px; text-align:center; color:var(--muted); background:#fafbfc; font-size:14px; }
  #dropzone.over{ border-color:var(--blue); background:#eef5ff; color:var(--blue); }
  .g3{ display:grid; grid-template-columns:1fr 1fr 1fr; gap:14px; }
  .g2{ display:grid; grid-template-columns:1fr 1fr; gap:14px; margin-top:8px; }
  .sn{ display:flex; gap:8px; align-items:center; }
  .sn input[type=range]{ flex:1; }
  .sn .num{ width:64px; }
  .hires{ border:1px solid var(--line); border-radius:7px; padding:9px 12px; margin:10px 0; color:var(--muted); display:flex; justify-content:space-between; align-items:center; }
  .hires label{ cursor:pointer; }
  .whb{ display:grid; grid-template-columns:1fr 44px 160px; gap:12px; align-items:end; margin-top:8px; }
  .whcol,.batchcol{ display:flex; flex-direction:column; gap:10px; }
  .swap{ height:34px; align-self:center; border:1px solid var(--line); background:#fff; border-radius:7px; cursor:pointer; font-size:15px; }
</style>
</head>
<body>
  <div class="topbar">
    <div class="title">Anima 画像生成</div>
    <div class="field" style="min-width:280px"><label>Checkpoint</label>
      <div style="display:flex; gap:6px; align-items:center;">
        <select id="model" style="flex:1"></select>
        <button class="smallbtn" id="model_refresh" title="モデル/LoRA/ControlNet 一覧を再取得（新規追加を反映）" style="padding:6px 10px;">⟳</button>
      </div>
    </div>
    <div class="field"><label>VAE</label><select id="vae" style="width:210px"></select></div>
    <div class="field"><label>Text Encoder</label><select id="clip" style="width:210px"></select></div>
  </div>
  <div class="tabs">
    <div class="tab active" id="tab-t2i">txt2img</div>
    <div class="tab" id="tab-inpaint">inpaint</div>
    <div class="tab" id="tab-tagger">Tagger</div>
    <div class="tab" id="tab-png">PNG Info</div>
    <div class="tab" id="tab-wildcard">wildcard</div>
    <div class="tab" id="tab-scheduler">scheduler</div>
    <div class="tab" id="tab-setting">setting</div>
  </div>

  <div id="panel-t2i">
  <div class="wrap">
    <div class="left">
      <div class="card">
        <div class="promptbox"><textarea id="prompt" rows="4" placeholder="Prompt"></textarea><span class="counter" id="pc">0</span></div>
        <div style="height:8px"></div>
        <div class="promptbox"><textarea id="negative" rows="3" placeholder="Negative Prompt"></textarea><span class="counter" id="nc">0</span></div>
        <label style="cursor:pointer; display:inline-flex; align-items:center; gap:6px; margin-top:8px; font-size:12px;"><input type="checkbox" id="negpip"> NegPiP（プロンプト内のマイナス強度 <code>(tag:-1.3)</code> を有効化）</label>
        <div class="promptbox" style="margin-top:10px"><textarea id="ja_input" rows="2" placeholder="日本語で入力 → 下のボタンで英語に翻訳して prompt 末尾に追記"></textarea></div>
        <div class="row" style="margin-top:6px; gap:8px;">
          <button class="smallbtn" id="tr_tag" title="日本語を Danbooru タグ列に変換">→ タグ翻訳</button>
          <button class="smallbtn" id="tr_nat" title="日本語を自然な英文プロンプトに変換">→ 自然文翻訳</button>
          <span class="status" id="tr_status" style="margin:0; flex:1;"></span>
        </div>
      </div>

      <div class="card">
        <h3>Generation</h3>
        <div class="g3">
          <div class="field"><label>Sampling Method</label><select id="sampler"></select></div>
          <div class="field"><label>Schedule Type</label><select id="scheduler"></select></div>
          <div class="field"><label>Sampling Steps</label><div class="sn"><input type="range" id="steps_r" min="1" max="60" value="30"><input class="num" id="steps" value="30"></div></div>
        </div>
        <div class="hires" style="flex-direction:column; align-items:stretch;">
          <label style="cursor:pointer;"><input type="checkbox" id="hires"> Hires. fix（高解像度補助）</label>
          <div id="hires_body" style="display:none; margin-top:10px;">
            <div class="g3">
              <div class="field"><label>Upscaler</label><select id="hr_upscaler"></select></div>
              <div class="field"><label>Hires steps（0=同じ）</label><div class="sn"><input type="range" id="hr_steps_r" min="0" max="60" value="0"><input class="num" id="hr_steps" value="0"></div></div>
              <div class="field"><label>Denoising strength</label><div class="sn"><input type="range" id="hr_denoise_r" min="0" max="1" step="0.05" value="0.5"><input class="num" id="hr_denoise" value="0.5"></div></div>
            </div>
            <div class="field" style="margin-top:8px; max-width:360px;"><label>Upscale by（倍率）</label><div class="sn"><input type="range" id="hr_by_r" min="1" max="2.5" step="0.05" value="1.5"><input class="num" id="hr_by" value="1.5"></div></div>
          </div>
        </div>
        <div class="whb">
          <div class="whcol">
            <div class="field"><label>Width</label><div class="sn"><input type="range" id="width_r" min="512" max="1536" step="8" value="896"><input class="num" id="width" value="896"></div></div>
            <div class="field"><label>Height</label><div class="sn"><input type="range" id="height_r" min="512" max="1536" step="8" value="1152"><input class="num" id="height" value="1152"></div></div>
          </div>
          <button class="swap" id="swap" title="幅と高さを入替">⇅</button>
          <div class="batchcol">
            <div class="field"><label>Batch Count</label><input class="num" id="batch_count" value="1"></div>
            <div class="field"><label>Batch Size</label><input class="num" id="batch_size" value="1"></div>
          </div>
        </div>
        <div class="g2">
          <div class="field"><label>Shift</label><div class="sn"><input type="range" id="shift_r" min="0" max="6" step="0.1" value="3"><input class="num" id="shift" value="3"></div></div>
          <div class="field"><label>CFG Scale</label><div class="sn"><input type="range" id="cfg_r" min="1" max="12" step="0.1" value="4"><input class="num" id="cfg" value="4"></div></div>
        </div>
        <div class="row">
          <div class="field" style="flex:3"><label>Seed (-1=random)</label><input id="seed" value="-1"></div>
          <button class="smallbtn" id="rndseed" title="ランダムseed" style="align-self:flex-end; height:32px">🎲</button>
          <div class="field" style="flex:2"><label>ファイル名(空=自動5桁連番)</label><input id="desc"></div>
        </div>
      </div>

      <div class="card">
        <h3>Lora（最大6・選択＋強度）</h3>
        <div id="loras"></div>
        <button class="smallbtn" id="addlora">＋ LoRA行を追加</button>
        <datalist id="loralist"></datalist>
      </div>

      <div class="card">
        <h3>ControlNet (Anima-LLLite / anytest相当)</h3>
        <label style="display:flex;gap:6px;align-items:center;margin-bottom:8px;cursor:pointer"><input type="checkbox" id="cn_enable"> 有効化</label>
        <div class="row">
          <div class="field" style="flex:2"><label>重み (weight)</label><select id="cn_weight"></select></div>
          <div class="field"><label>Strength</label><div class="sn"><input type="range" id="cn_strength_r" min="0" max="2" step="0.05" value="1"><input class="num" id="cn_strength" value="1.0"></div></div>
        </div>
        <div class="row">
          <div class="field"><label>start %</label><input class="num" id="cn_start" value="0.0"></div>
          <div class="field"><label>end %</label><input class="num" id="cn_end" value="1.0"></div>
          <div class="field"></div>
        </div>
        <div id="cn_drop" style="border:2px dashed var(--line);border-radius:8px;padding:22px;text-align:center;color:var(--muted);background:#fafbfc;margin-top:8px;cursor:pointer">条件画像（線画／ラフ／グレースケール等）をドロップ or クリック</div>
        <input type="file" id="cn_file" accept="image/*" style="display:none">
        <div id="cn_preview" style="margin-top:8px"></div>
      </div>
      <div class="card">
        <h3>ADetailer（顔の自動高精細化 / FaceDetailer）</h3>
        <label style="cursor:pointer;"><input type="checkbox" id="ad_enable"> 有効化</label>
        <div id="ad_body" style="display:none; margin-top:8px;">
          <div class="g2">
            <div class="field"><label>検出モデル</label><select id="ad_model"></select></div>
            <div class="field"><label>Denoise</label><div class="sn"><input type="range" id="ad_denoise_r" min="0" max="1" step="0.05" value="0.4"><input class="num" id="ad_denoise" value="0.4"></div></div>
          </div>
          <div class="g2" style="margin-top:8px;">
            <div class="field"><label>Steps（0=同じ）</label><div class="sn"><input type="range" id="ad_steps_r" min="0" max="60" value="0"><input class="num" id="ad_steps" value="0"></div></div>
            <div class="field"><label>検出しきい値</label><div class="sn"><input type="range" id="ad_thr_r" min="0.1" max="0.9" step="0.05" value="0.5"><input class="num" id="ad_thr" value="0.5"></div></div>
          </div>
          <div class="promptbox" style="margin-top:8px;"><textarea id="ad_prompt" rows="2" placeholder="顔用プロンプト（空＝本体プロンプトを流用）"></textarea></div>
        </div>
      </div>
    </div>

    <div class="right">
      <button class="genbtn" id="gen">Generate</button>
      <div class="status" id="status">準備中...</div>
      <div class="card" id="tagfinder-card" style="margin-top:12px">
        <h3>TagFinder — 日本語/英語でタグ検索（クリックで prompt に追加）</h3>
        <input id="tf_q" placeholder="例: 笑顔 ／ smile ／ 青い髪" style="width:100%; box-sizing:border-box;" autocomplete="off">
        <div id="tf_list" style="margin-top:8px; max-height:300px; overflow:auto; font-size:12px;"><span style="color:#bbb">検索語を入力</span></div>
      </div>
      <div class="card" style="margin-top:12px">
        <div id="preview"><span style="color:#bbb">プレビュー</span></div>
        <button class="smallbtn" id="reload" style="margin-top:8px">最近の画像を更新</button>
        <div class="recent" id="recent"></div>
      </div>
      <div class="card" id="lastinfo-card" style="margin-top:12px; display:none;">
        <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:6px;">
          <span style="font-weight:600; font-size:12px; color:#666;">生成設定（クリック画像／最後の生成）</span>
          <span style="display:flex; gap:6px;">
            <button class="smallbtn" id="lastinfo-t2i" style="padding:2px 8px; background:linear-gradient(180deg,#7fb2ff,#3b82f6); color:#fff; border:none;">→ t2i</button>
            <button class="smallbtn" id="lastinfo-copy" style="padding:2px 8px;">コピー</button>
          </span>
        </div>
        <div id="lastinfo" style="font-size:11px; white-space:pre-wrap; word-break:break-word; font-family:monospace; line-height:1.5; max-height:320px; overflow:auto; color:#333;"></div>
      </div>
    </div>
  </div>
  </div>

  <div id="panel-png" style="display:none; padding:14px 16px;">
    <div style="display:grid; grid-template-columns: 1fr 1fr; gap:14px; align-items:start;">
      <div class="card">
        <h3>PNG Info — 画像をドラッグ＆ドロップ（クリックで選択も可）</h3>
        <div id="dropzone">ここに生成済みPNGをドロップ</div>
        <input type="file" id="pngfile" accept="image/png" style="display:none">
        <button class="genbtn" id="send-t2i" style="margin-top:12px; background:linear-gradient(180deg,#7fb2ff,#3b82f6); box-shadow:0 2px 6px rgba(59,130,246,.4);">→ txt2img に送る</button>
        <div class="status" id="png-status"></div>
      </div>
      <div class="card">
        <div id="png-preview" style="width:100%; height:340px; background:#fafbfc; border:1px solid var(--line); border-radius:8px; display:flex; align-items:center; justify-content:center; overflow:hidden;"><span style="color:#bbb">プレビュー</span></div>
        <pre id="png-text" style="white-space:pre-wrap; word-break:break-word; font-size:12px; background:#f7f8fa; border:1px solid var(--line); border-radius:8px; padding:10px; margin-top:10px; max-height:300px; overflow:auto;"></pre>
      </div>
    </div>
  </div>

  <div id="panel-inpaint" style="display:none; padding:14px 16px;">
    <div style="display:grid; grid-template-columns: 1fr 40%; gap:14px; align-items:start;">
      <div>
        <div class="card">
          <h3>Inpaint — 元画像を読み込み、白く塗った所だけ再生成</h3>
          <div class="row">
            <button class="smallbtn" id="ip_load">元画像を選択</button>
            <input type="file" id="ip_file" accept="image/*" style="display:none">
            <div class="field" style="flex:1"><label>ブラシサイズ</label><div class="sn"><input type="range" id="ip_brush_r" min="5" max="150" value="40"><input class="num" id="ip_brush" value="40"></div></div>
            <button class="smallbtn" id="ip_clear">マスク消去</button>
          </div>
          <div style="margin-top:8px; max-width:100%; overflow:auto; border:1px solid var(--line); border-radius:8px; background:#eee; text-align:center;">
            <canvas id="ip_canvas" style="max-width:100%; touch-action:none; cursor:crosshair;"></canvas>
          </div>
          <div style="color:var(--muted); font-size:11px; margin-top:4px">ドラッグで塗り（白＝再生成領域）。塗り直しは「マスク消去」。</div>
        </div>
        <div class="card">
          <div class="promptbox"><textarea id="ip_prompt" rows="3" placeholder="Inpaint Prompt（塗った所に描きたい内容）"></textarea></div>
          <div style="height:8px"></div>
          <div class="promptbox"><textarea id="ip_negative" rows="2" placeholder="Negative Prompt"></textarea></div>
          <div class="row" style="margin-top:8px">
            <div class="field" style="flex:2"><label>weight</label><select id="ip_weight"></select></div>
            <div class="field"><label>Strength</label><input class="num" id="ip_strength" value="1.0"></div>
            <div class="field"><label>Denoise</label><input class="num" id="ip_denoise" value="1.0"></div>
          </div>
          <div style="color:var(--muted); font-size:11px; margin-top:6px">モデル / LoRA / Sampler / Steps / CFG / Shift / Seed は txt2img タブの設定を使用</div>
        </div>
      </div>
      <div>
        <button class="genbtn" id="ip_gen">Inpaint 生成</button>
        <div class="status" id="ip_status"></div>
        <div class="card" style="margin-top:12px"><div id="ip_preview" style="width:100%; height:560px; background:#fafbfc; border:1px solid var(--line); border-radius:8px; display:flex; align-items:center; justify-content:center; overflow:hidden;"><span style="color:#bbb">結果プレビュー</span></div></div>
      </div>
    </div>
  </div>

  <div id="panel-wildcard" style="display:none; padding:14px 16px;">
    <div style="display:grid; grid-template-columns: 1fr 1fr; gap:14px; align-items:start;">
      <div class="card">
        <input id="wc_search" placeholder="Search in wildcard names..." style="width:100%; box-sizing:border-box;">
        <div id="wc_list" style="margin-top:8px; max-height:560px; overflow:auto; font-size:13px; line-height:1.7;"></div>
      </div>
      <div>
        <div class="card">
          <div class="field"><label>ワイルドカード（コピペ用） / Wildcards token</label></div>
          <div class="row" style="margin-top:4px">
            <input id="wc_token" readonly placeholder="__name__" style="flex:1; font-family:monospace;">
            <button class="smallbtn" id="wc_copy">コピー</button>
            <button class="smallbtn" id="wc_insert">→ プロンプトへ</button>
          </div>
        </div>
        <div class="card">
          <div class="field"><label>ファイルエディター / File editor （<span id="wc_curname">—</span>.txt）</label></div>
          <textarea id="wc_editor" rows="16" style="width:100%; box-sizing:border-box; font-family:monospace; margin-top:4px;"></textarea>
          <div class="row" style="margin-top:8px; align-items:center;">
            <button class="smallbtn" id="wc_save">保存</button>
            <button class="smallbtn" id="wc_reload">再読込</button>
            <span class="status" id="wc_status"></span>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div id="panel-setting" style="display:none; padding:14px 16px; max-width:780px;">
    <div class="card">
      <h3 style="margin:0 0 14px;">設定 / Settings</h3>
      <div class="field" style="margin-bottom:16px;">
        <label>保存形式</label>
        <div style="display:flex; gap:18px; margin-top:5px;">
          <label style="cursor:pointer;"><input type="radio" name="imgfmt" value="png" checked> PNG</label>
          <label style="cursor:pointer;"><input type="radio" name="imgfmt" value="jpg"> JPG（メタ埋込）</label>
        </div>
      </div>
      <div class="field" style="margin-bottom:16px;">
        <label>保存先フォルダ（output base）</label>
        <input id="set_outbase" style="width:100%; box-sizing:border-box; font-family:monospace;" placeholder="例: ...\ComfyUI\output">
        <div style="color:var(--muted); font-size:11px; margin-top:3px;">この下に <code>YYYY-MM-DD_Anima</code> フォルダを作って保存します。空欄なら既定。</div>
      </div>
      <div class="field" style="margin-bottom:16px;">
        <label>連番後のファイル名</label>
        <div style="display:flex; flex-direction:column; gap:7px; margin-top:5px;">
          <label style="cursor:pointer;"><input type="radio" name="fnmode" value="none" checked> なし（連番のみ／例: 00001.png）</label>
          <label style="cursor:pointer;"><input type="radio" name="fnmode" value="prompt"> プロンプト先頭 <input class="num" id="set_chars" value="40" style="width:56px;"> 文字（例: 00001_1girl_solo_….png）</label>
          <label style="cursor:pointer;"><input type="radio" name="fnmode" value="fixed"> 固定文字 <input id="set_fixed" style="width:220px;" placeholder="例: kasumi"></label>
        </div>
        <div style="color:var(--muted); font-size:11px; margin-top:3px;">※ txt2img の「ファイル名」欄に入力した場合はそちらが優先されます。</div>
      </div>
      <button class="genbtn" id="set_save" style="background:linear-gradient(180deg,#7fb2ff,#3b82f6); max-width:200px;">設定を保存</button>
      <span class="status" id="set_status" style="margin-left:10px;"></span>
    </div>
  </div>

  <div id="panel-scheduler" style="display:none; padding:14px 16px;">
    <div style="display:flex; gap:8px; align-items:center; margin-bottom:10px; flex-wrap:wrap;">
      <button class="smallbtn" id="q_pause">Pause</button>
      <button class="smallbtn" id="q_refresh">Refresh</button>
      <button class="smallbtn" id="q_clear">Clear</button>
      <button class="smallbtn" id="q_cleardone">完了を消去</button>
      <button class="smallbtn" id="q_export">Export</button>
      <button class="smallbtn" id="q_import">Import</button>
      <input type="file" id="q_import_file" accept="application/json" style="display:none">
      <input id="q_search" placeholder="Search プロンプト..." style="flex:1; min-width:160px;">
      <span class="status" id="q_status"></span>
    </div>
    <table style="width:100%; border-collapse:collapse; font-size:12px;">
      <thead><tr style="text-align:left; border-bottom:2px solid var(--line); color:#555;">
        <th style="padding:6px;">Task Id</th><th>種類</th><th>状態</th><th style="width:42%;">プロンプト</th><th>Negative Prompt</th><th>実行</th>
      </tr></thead>
      <tbody id="q_rows"></tbody>
    </table>
    <div id="q_empty" style="text-align:center; color:var(--muted); padding:40px;">No Rows To Show</div>
  </div>

  <div id="panel-tagger" style="display:none; padding:14px 16px;">
    <div style="display:grid; grid-template-columns: 1fr 1fr; gap:14px; align-items:start;">
      <div class="card">
        <h3>Tagger（PixAI v0.9）— 画像からタグ抽出</h3>
        <div id="tg_drop" style="border:2px dashed var(--line);border-radius:8px;padding:22px;text-align:center;color:var(--muted);background:#fafbfc;cursor:pointer">参考画像をドロップ or クリック</div>
        <input type="file" id="tg_file" accept="image/*" style="display:none">
        <div class="row" style="align-items:flex-end; gap:10px; margin-top:10px;">
          <div class="field" style="flex:1"><label>しきい値（confidence）</label><div class="sn"><input type="range" id="tg_thr_r" min="0.1" max="0.9" step="0.05" value="0.35"><input class="num" id="tg_thr" value="0.35"></div></div>
          <button class="smallbtn" id="tg_run" style="height:32px;">タグ抽出</button>
        </div>
        <div class="status" id="tg_status" style="margin-top:6px;">初回はモデルDL（約1.27GB）で時間がかかります</div>
        <label style="font-size:12px; color:var(--muted); margin-top:10px; display:block;">カンマ区切り（編集可・Generate / promptへ挿入 はこれを使用）</label>
        <div class="promptbox"><textarea id="tg_comma" rows="4" placeholder="タグ抽出するとここに出ます"></textarea></div>
        <label style="font-size:12px; color:var(--muted); margin-top:8px; display:block;">区分ごと（改行区切り・参考表示）</label>
        <div class="promptbox"><textarea id="tg_cat" rows="8" readonly placeholder="区分ごとの内訳"></textarea></div>
        <div class="row" style="gap:8px; margin-top:8px;">
          <button class="smallbtn" id="tg_insert" style="flex:1;">→ promptへ挿入（t2iへ）</button>
          <button class="genbtn" id="tg_gen" style="flex:1;">Generate（今のt2i設定で試し生成）</button>
        </div>
      </div>
      <div class="card">
        <h3>プレビュー（参考画像 ｜ 生成画像）</h3>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px;">
          <div><div style="font-size:12px;color:var(--muted);margin-bottom:4px;">参考にした画像</div><div id="tg_ref" style="min-height:220px;border:1px solid var(--line);border-radius:6px;display:flex;align-items:center;justify-content:center;color:#bbb;">未選択</div></div>
          <div><div style="font-size:12px;color:var(--muted);margin-bottom:4px;">生成した画像</div><div id="tg_gen_prev" style="min-height:220px;border:1px solid var(--line);border-radius:6px;display:flex;align-items:center;justify-content:center;color:#bbb;">未生成</div></div>
        </div>
        <div class="status" id="tg_gen_status" style="margin-top:6px;"></div>
      </div>
    </div>
  </div>

<script>
let DATEDIR = "";
const $ = id => document.getElementById(id);
function opt(sel, arr, val){ sel.innerHTML=""; arr.forEach(v=>{ const o=document.createElement("option"); o.value=v; o.textContent=v; sel.appendChild(o);}); if(val) sel.value=val; }
function bindSlider(rangeId, numId){ const r=$(rangeId), n=$(numId); r.oninput=()=>n.value=r.value; n.oninput=()=>{ r.value=n.value; }; }
["steps","width","height","cfg","shift"].forEach(k=>bindSlider(k+"_r",k));
$("swap").onclick=()=>{ const w=$("width").value, h=$("height").value; $("width").value=h; $("width_r").value=h; $("height").value=w; $("height_r").value=w; };
$("rndseed").onclick=()=>{ $("seed").value="-1"; };
// ---- ControlNet ----
let cnImageData=null;
bindSlider("cn_strength_r","cn_strength");
function handleCN(file){ if(!file)return; const rd=new FileReader(); rd.onload=()=>{ cnImageData=rd.result; $("cn_preview").innerHTML="<img src='"+rd.result+"' style='max-width:100%;max-height:180px;border:1px solid var(--line);border-radius:6px'>"; $("cn_enable").checked=true; }; rd.readAsDataURL(file); }
const cnd=$("cn_drop");
["dragenter","dragover"].forEach(e=>cnd.addEventListener(e,ev=>{ev.preventDefault();cnd.style.borderColor="#3b82f6";}));
["dragleave","drop"].forEach(e=>cnd.addEventListener(e,ev=>{ev.preventDefault();cnd.style.borderColor="";}));
cnd.addEventListener("drop",ev=>{ev.preventDefault();handleCN(ev.dataTransfer.files[0]);});
cnd.addEventListener("click",()=>$("cn_file").click());
$("cn_file").addEventListener("change",ev=>handleCN(ev.target.files[0]));

// ---- Inpaint canvas ----
let ipImg=null, ipSrcData=null, ipMask=null, ipPainting=false;
bindSlider("ip_brush_r","ip_brush");
$("ip_load").onclick=()=>$("ip_file").click();
$("ip_file").addEventListener("change",ev=>{
  const f=ev.target.files[0]; if(!f) return;
  const rd=new FileReader();
  rd.onload=()=>{ ipSrcData=rd.result; const im=new Image(); im.onload=()=>ipSetup(im); im.src=rd.result; };
  rd.readAsDataURL(f);
});
function ipSetup(im){
  ipImg=im;
  const cv=$("ip_canvas"); cv.width=im.naturalWidth; cv.height=im.naturalHeight;
  ipMask=document.createElement("canvas"); ipMask.width=im.naturalWidth; ipMask.height=im.naturalHeight;
  ipRedraw();
}
function ipRedraw(){
  if(!ipImg) return;
  const cv=$("ip_canvas"), ctx=cv.getContext("2d");
  ctx.clearRect(0,0,cv.width,cv.height); ctx.drawImage(ipImg,0,0);
  ctx.save(); ctx.globalAlpha=0.5; ctx.drawImage(ipMask,0,0); ctx.restore();
}
function ipPaintAt(e){
  const cv=$("ip_canvas"), rect=cv.getBoundingClientRect();
  const sx=cv.width/rect.width, sy=cv.height/rect.height;
  const x=(e.clientX-rect.left)*sx, y=(e.clientY-rect.top)*sy;
  const r=(parseFloat($("ip_brush").value)||40)*sx/2;
  const m=ipMask.getContext("2d"); m.fillStyle="#ffffff"; m.beginPath(); m.arc(x,y,r,0,Math.PI*2); m.fill();
  ipRedraw();
}
(function(){ const cv=$("ip_canvas");
  cv.addEventListener("pointerdown",e=>{ if(!ipImg)return; ipPainting=true; try{cv.setPointerCapture(e.pointerId);}catch(_){} ipPaintAt(e); });
  cv.addEventListener("pointermove",e=>{ if(ipPainting) ipPaintAt(e); });
  cv.addEventListener("pointerup",()=>ipPainting=false);
  cv.addEventListener("pointerleave",()=>ipPainting=false);
})();
$("ip_clear").onclick=()=>{ if(ipMask){ ipMask.getContext("2d").clearRect(0,0,ipMask.width,ipMask.height); ipRedraw(); } };
function ipExportMask(){
  const ex=document.createElement("canvas"); ex.width=ipMask.width; ex.height=ipMask.height;
  const c=ex.getContext("2d"); c.fillStyle="#000"; c.fillRect(0,0,ex.width,ex.height); c.drawImage(ipMask,0,0);
  return ex.toDataURL("image/png");
}
$("ip_gen").onclick=async()=>{
  if(!ipImg){ $("ip_status").textContent="先に元画像を選択してください"; $("ip_status").className="status err"; return; }
  const btn=$("ip_gen"); btn.disabled=true; $("ip_status").textContent="Inpaint生成中..."; $("ip_status").className="status busy";
  const body={ prompt:$("ip_prompt").value, negative:$("ip_negative").value, model:$("model").value, vae:$("vae").value, clip:$("clip").value,
    sampler:$("sampler").value, scheduler:$("scheduler").value, steps:$("steps").value,
    width:$("width").value, height:$("height").value, cfg:$("cfg").value, shift:$("shift").value, seed:$("seed").value,
    batch_count:"1", batch_size:"1", desc:$("desc").value, format:imgFmt(), loras:collectLoras(),
    inpaint:{ enable:true, weight:$("ip_weight").value, strength:$("ip_strength").value, denoise:$("ip_denoise").value, start:"0", end:"1", source_b64:ipSrcData, mask_b64:ipExportMask() } };
  try{
    const d=await (await fetch("/api/enqueue",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})).json();
    const j=await pollJob(d.id, jj=>{ $("ip_status").textContent=(jj.status==="running"?"Inpaint生成中...":"キュー待ち..."); $("ip_status").className="status busy"; });
    if(j.status==="error"){ $("ip_status").textContent="エラー: "+j.error; $("ip_status").className="status err"; }
    else{ const last=j.images[j.images.length-1]; $("ip_preview").innerHTML="<img src='/api/image?path="+encodeURIComponent(last)+"' style='max-width:100%;max-height:100%;object-fit:contain'>"; $("ip_status").textContent="完了 seed="+j.seed; $("ip_status").className="status ok"; const rr=await fetch("/api/recent"); loadRecent((await rr.json()).recent); showLastInfo(last); }
  }catch(e){ $("ip_status").textContent="通信エラー: "+e; $("ip_status").className="status err"; }
  btn.disabled=false;
};
function autoGrow(el){ if(!el) return; el.style.height="auto"; el.style.height=Math.min(el.scrollHeight+2, 500)+"px"; }
$("prompt").oninput=()=>{ $("pc").textContent=$("prompt").value.length; autoGrow($("prompt")); };
$("negative").oninput=()=>{ $("nc").textContent=$("negative").value.length; autoGrow($("negative")); };

function addLoraRow(name="", strength=""){
  const rows=$("loras"); if(rows.children.length>=6) return;
  const div=document.createElement("div"); div.className="lorarow";
  div.innerHTML=`<input list="loralist" placeholder="(なし)" value="${name}"><input class="num" value="${strength}" placeholder="0.0"><button class="smallbtn">×</button>`;
  div.querySelector("button").onclick=()=>div.remove();
  rows.appendChild(div);
}
$("addlora").onclick=()=>addLoraRow();

function collectLoras(){
  const out=[];
  $("loras").querySelectorAll(".lorarow").forEach(r=>{
    const ins=r.querySelectorAll("input"); const name=ins[0].value.trim(); const s=ins[1].value.trim();
    if(name) out.push({name:name, strength: parseFloat(s||"1")});
  });
  return out;
}
function setLoras(arr){
  $("loras").innerHTML="";
  if(!arr || !arr.length){ addLoraRow("",""); return; }
  arr.slice(0,6).forEach(l=>addLoraRow(l.name, l.strength));
}

function setStatus(t, cls){ const s=$("status"); s.textContent=t; s.className="status "+(cls||""); }

const STATE_KEY="anima_ui_state_demo_v1";
function collectState(){
  return { prompt:$("prompt").value, negative:$("negative").value, model:$("model").value,
    sampler:$("sampler").value, scheduler:$("scheduler").value, steps:$("steps").value,
    width:$("width").value, height:$("height").value, cfg:$("cfg").value, shift:$("shift").value,
    seed:$("seed").value, batch_count:$("batch_count").value, batch_size:$("batch_size").value,
    desc:$("desc").value, negpip:$("negpip").checked, loras:collectLoras() };
}
function saveState(){ try{ localStorage.setItem(STATE_KEY, JSON.stringify(collectState())); }catch(e){} }
function applyState(s){
  applyMeta(s);
  if(s.batch_count!==undefined)$("batch_count").value=s.batch_count;
  if(s.batch_size!==undefined)$("batch_size").value=s.batch_size;
  if(s.desc!==undefined)$("desc").value=s.desc;
  if(s.negpip!==undefined)$("negpip").checked=!!s.negpip;
}
let _saveT=null;
function saveDebounced(){ clearTimeout(_saveT); _saveT=setTimeout(saveState, 400); }

function fillLoraList(arr){
  const dl=$("loralist"); if(!dl) return; dl.innerHTML="";
  (arr||[]).slice().sort((a,b)=>{
    const na=a.replace(/\\/g,"/"), nb=b.replace(/\\/g,"/");
    const ia=na.indexOf("/"), ib=nb.indexOf("/");
    const sa=ia<0?"￿":na.slice(0,ia).toLowerCase();
    const sb=ib<0?"￿":nb.slice(0,ib).toLowerCase();
    if(sa!==sb) return sa<sb?-1:1;
    return na.toLowerCase().localeCompare(nb.toLowerCase());
  }).forEach(l=>{ const o=document.createElement("option"); o.value=l; dl.appendChild(o); });
}
async function refreshModels(){
  const btn=$("model_refresh"); if(btn) btn.disabled=true;
  try{
    const d=await (await fetch("/api/refresh")).json();
    const cur=$("model").value;
    opt($("model"), d.models||[], (d.models||[]).includes(cur)?cur:((d.models||[])[0]));
    fillLoraList(d.loras);
    const vc=$("vae").value, clc=$("clip").value;
    opt($("vae"), d.vaes||[], (d.vaes||[]).includes(vc)?vc:((d.vaes||[])[0]));
    opt($("clip"), d.clips||[], (d.clips||[]).includes(clc)?clc:((d.clips||[])[0]));
    const cw=$("cn_weight"), iw=$("ip_weight"); const cc=cw.value, ic=iw.value;
    cw.innerHTML=""; iw.innerHTML="";
    (d.controlnets||[]).forEach(c=>{ cw.appendChild(new Option(c,c)); iw.appendChild(new Option(c,c)); });
    if((d.controlnets||[]).includes(cc)) cw.value=cc;
    if((d.controlnets||[]).includes(ic)) iw.value=ic;
    fillUpscalers(d.upscalers);
    fillAdetailers(d.adetailers);
    setStatus("一覧を更新しました（モデル/LoRA/VAE/CLIP/ControlNet/Upscaler/ADetailer）","ok");
  }catch(e){ setStatus("更新失敗: "+e,"err"); }
  if(btn) btn.disabled=false;
}
$("model_refresh").onclick=refreshModels;
function fillUpscalers(models){
  const sel=$("hr_upscaler"); if(!sel) return; const cur=sel.value; sel.innerHTML="";
  [["latent:bislerp","Latent (bislerp)"],["latent:bicubic","Latent (bicubic)"],["latent:bilinear","Latent (bilinear)"],["latent:nearest-exact","Latent (nearest)"]].forEach(o=>sel.appendChild(new Option(o[1],o[0])));
  (models||[]).forEach(m=>sel.appendChild(new Option(m,m)));
  if(cur && [...sel.options].some(o=>o.value===cur)) sel.value=cur;
}
bindSlider("hr_steps_r","hr_steps"); bindSlider("hr_denoise_r","hr_denoise"); bindSlider("hr_by_r","hr_by");
$("hires").onchange=()=>{ $("hires_body").style.display=$("hires").checked?"block":"none"; };
function fillAdetailers(models){
  const sel=$("ad_model"); if(!sel) return; const cur=sel.value; sel.innerHTML="";
  (models||[]).forEach(m=>sel.appendChild(new Option(m,m)));
  if(cur && [...sel.options].some(o=>o.value===cur)) sel.value=cur;
}
bindSlider("ad_denoise_r","ad_denoise"); bindSlider("ad_steps_r","ad_steps"); bindSlider("ad_thr_r","ad_thr");
$("ad_enable").onchange=()=>{ $("ad_body").style.display=$("ad_enable").checked?"block":"none"; };
async function init(){
  const r=await fetch("/api/init"); const d=await r.json();
  DATEDIR=d.dateDir;
  opt($("model"), d.models||[], d.model_default||((d.models||[])[0]));
  opt($("sampler"), d.samplers||["er_sde"], "er_sde");
  opt($("scheduler"), d.schedulers||["simple"], "simple");
  opt($("vae"), d.vaes||[], d.vae); opt($("clip"), d.clips||[], d.clip);
  fillLoraList(d.loras);
  fillUpscalers(d.upscalers);
  fillAdetailers(d.adetailers);
  const cw=$("cn_weight"); cw.innerHTML=""; (d.controlnets||[]).forEach(c=>{ const o=document.createElement("option"); o.value=c; o.textContent=c; cw.appendChild(o); });
  if((d.controlnets||[]).indexOf("anima-lllite-any-test-like-v2.safetensors")>=0) cw.value="anima-lllite-any-test-like-v2.safetensors";
  const iw=$("ip_weight"); iw.innerHTML=""; (d.controlnets||[]).forEach(c=>{ const o=document.createElement("option"); o.value=c; o.textContent=c; iw.appendChild(o); });
  if((d.controlnets||[]).indexOf("anima-lllite-inpainting-v2.safetensors")>=0) iw.value="anima-lllite-inpainting-v2.safetensors";
  if(!$("ip_negative").value) $("ip_negative").value="worst quality, low quality, score_1, score_2, score_3, blurry, jpeg artifacts, censored, mosaic censoring, bar censor, bad anatomy, bad hands, extra digits, fewer digits";
  let saved=null; try{ saved=JSON.parse(localStorage.getItem(STATE_KEY)||"null"); }catch(e){}
  if(saved){
    applyState(saved);
    setStatus("前回の設定を復元しました (LoRA "+d.loras.length+"件)", "ok");
  } else {
    setLoras(null);
    $("prompt").value="";
    $("negative").value="worst quality, low quality, score_1, score_2, score_3, blurry, jpeg artifacts, censored, mosaic censoring, bar censor, bad anatomy, bad hands, extra digits, fewer digits";
    setStatus("準備OK (LoRA "+d.loras.length+"件)", "ok");
  }
  $("pc").textContent=$("prompt").value.length; $("nc").textContent=$("negative").value.length; autoGrow($("prompt")); autoGrow($("negative"));
  loadRecent(d.recent);
  document.addEventListener("input", saveDebounced);
  document.addEventListener("change", saveDebounced);
}

function loadRecent(list){
  const box=$("recent"); box.innerHTML="";
  (list||[]).forEach(name=>{
    const path=DATEDIR + "/" + name;
    const img=document.createElement("img"); img.src="/api/image?path="+encodeURIComponent(path); img.title=name;
    img.onclick=()=>{ $("preview").innerHTML="<img src='/api/image?path="+encodeURIComponent(path)+"'>"; showLastInfo(path); };
    box.appendChild(img);
  });
}
$("reload").onclick=async()=>{ const r=await fetch("/api/recent"); const d=await r.json(); loadRecent(d.recent); };

function applyMeta(m){
  if(m.prompt!==undefined)$("prompt").value=m.prompt;
  if(m.negative!==undefined)$("negative").value=m.negative;
  if(m.seed!==undefined&&m.seed!==null)$("seed").value=m.seed;
  if(m.steps){$("steps").value=m.steps;$("steps_r").value=m.steps;}
  if(m.cfg!==undefined&&m.cfg!==null){$("cfg").value=m.cfg;$("cfg_r").value=m.cfg;}
  if(m.shift!==undefined&&m.shift!==null){$("shift").value=m.shift;$("shift_r").value=m.shift;}
  if(m.sampler)$("sampler").value=m.sampler;
  if(m.scheduler)$("scheduler").value=m.scheduler;
  if(m.width){$("width").value=m.width;$("width_r").value=m.width;}
  if(m.height){$("height").value=m.height;$("height_r").value=m.height;}
  if(m.model)$("model").value=m.model;
  if(m.loras)setLoras(m.loras);
  $("pc").textContent=$("prompt").value.length; $("nc").textContent=$("negative").value.length; autoGrow($("prompt")); autoGrow($("negative"));
}
async function loadSettings(path){
  setStatus("設定読込中...","busy");
  const r=await fetch("/api/meta?path="+encodeURIComponent(path)); const m=await r.json();
  applyMeta(m);
  $("preview").innerHTML="<img src='/api/image?path="+encodeURIComponent(path)+"'>";
  setStatus("設定を読み込みました","ok"); saveState();
}

function buildT2IBody(){
  return { prompt:$("prompt").value, negative:$("negative").value, model:$("model").value, vae:$("vae").value, clip:$("clip").value,
    sampler:$("sampler").value, scheduler:$("scheduler").value, steps:$("steps").value,
    width:$("width").value, height:$("height").value, cfg:$("cfg").value, shift:$("shift").value, seed:$("seed").value,
    batch_count:$("batch_count").value, batch_size:$("batch_size").value, desc:$("desc").value, format:imgFmt(), negpip:$("negpip").checked, loras:collectLoras(),
    control:{ enable:$("cn_enable").checked, weight:$("cn_weight").value, strength:$("cn_strength").value, start:$("cn_start").value, end:$("cn_end").value, image_b64:cnImageData },
    hires:{ enable:$("hires").checked, upscaler:$("hr_upscaler").value, steps:$("hr_steps").value, denoise:$("hr_denoise").value, upscale_by:$("hr_by").value },
    adetailer:{ enable:$("ad_enable").checked, model:$("ad_model").value, denoise:$("ad_denoise").value, steps:$("ad_steps").value, threshold:$("ad_thr").value, prompt:$("ad_prompt").value } };
}
async function pollJob(id, onstatus){
  while(true){
    await new Promise(rs=>setTimeout(rs,1000));
    const j=await (await fetch("/api/job?id="+encodeURIComponent(id))).json();
    if(onstatus) onstatus(j);
    if(j.status==="done"||j.status==="error"||!j.status) return j;
  }
}
$("gen").onclick=async()=>{
  const btn=$("gen"); btn.disabled=true; setStatus("キュー投入...","busy"); saveState();
  try{
    const d=await (await fetch("/api/enqueue",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(buildT2IBody())})).json();
    const j=await pollJob(d.id, jj=>setStatus(jj.status==="running"?"生成中...":"キュー待ち...","busy"));
    if(j.status==="error"){ setStatus("エラー: "+j.error,"err"); }
    else{ const last=j.images[j.images.length-1];
      $("preview").innerHTML="<img src='/api/image?path="+encodeURIComponent(last)+"'>";
      setStatus("完了 ("+j.images.length+"枚) seed="+j.seed, "ok");
      const rr=await fetch("/api/recent"); loadRecent((await rr.json()).recent);
      showLastInfo(last);
    }
  }catch(e){ setStatus("通信エラー: "+e,"err"); }
  btn.disabled=false;
};

// ---- タブ切替 ----
const ALL_TABS=["t2i","inpaint","tagger","png","wildcard","scheduler","setting"];
function showTab(t){
  ALL_TABS.forEach(k=>{
    const pn=$("panel-"+k); if(pn) pn.style.display=(t===k)?"":"none";
    const tb=$("tab-"+k); if(tb) tb.classList.toggle("active", t===k);
  });
  if(t==="scheduler"){ loadQueue(); startQueuePoll(); } else { stopQueuePoll(); }
}
ALL_TABS.forEach(k=>{ const tb=$("tab-"+k); if(tb) tb.onclick=()=>showTab(k); });

// ---- prompt 末尾追記ヘルパ（翻訳・TagFinder 共通） ----
function appendToPrompt(text){
  text=(text||"").trim(); if(!text) return;
  const p=$("prompt"); const cur=(p.value||"").trim();
  p.value = cur ? (cur.replace(/[,\s]*$/,"")+", "+text) : text;
  $("pc").textContent=p.value.length;
  if(typeof autoGrow==="function") autoGrow(p);
  if(typeof saveState==="function") saveState();
}

// ---- 日本語→英語 翻訳ボタン（OpenAI互換 /api/translate） ----
async function doTranslate(mode){
  const t=($("ja_input").value||"").trim();
  if(!t){ $("tr_status").textContent="日本語を入力してください"; $("tr_status").className="status err"; return; }
  $("tr_status").textContent="翻訳中..."; $("tr_status").className="status busy";
  try{
    const r=await fetch("/api/translate",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({text:t,mode:mode})});
    const d=await r.json();
    if(d.error){ $("tr_status").textContent="エラー: "+d.error; $("tr_status").className="status err"; return; }
    appendToPrompt(d.text||"");
    $("tr_status").textContent="翻訳完了（prompt 末尾に追記）"; $("tr_status").className="status ok";
  }catch(e){ $("tr_status").textContent="通信エラー"; $("tr_status").className="status err"; }
}
$("tr_tag").onclick=()=>doTranslate("tag");
$("tr_nat").onclick=()=>doTranslate("natural");

// ---- TagFinder（日本語/英語タグ検索・クリックで prompt 追加） ----
const TF_CATCOL={0:"#3b82f6",1:"#e23b3b",3:"#a855f7",4:"#2e9e54",5:"#f0883e"};
let tfTimer=null;
function tfRender(items){
  const box=$("tf_list");
  if(!items.length){ box.innerHTML="<span style='color:#bbb'>該当なし</span>"; return; }
  box.innerHTML="";
  items.forEach(it=>{
    const row=document.createElement("div");
    row.style.cssText="display:flex; align-items:center; gap:8px; padding:4px 2px; cursor:pointer; border-bottom:1px solid #f0f0f0;";
    row.onmouseover=()=>row.style.background="#f3f7ff"; row.onmouseout=()=>row.style.background="";
    const col=TF_CATCOL[it.c]||"#3b82f6";
    const cnt=it.p?Number(it.p).toLocaleString():"";
    row.innerHTML="<span style='color:"+col+"; font-weight:600;'>"+it.t.replace(/</g,"&lt;")+"</span>"+
      "<span style='color:#888;'>"+(it.j||"").replace(/</g,"&lt;")+"</span>"+
      "<span style='margin-left:auto; color:#bbb; font-size:11px;'>"+cnt+"</span>";
    row.onclick=()=>appendToPrompt(it.t);
    box.appendChild(row);
  });
}
async function tfSearch(){
  const q=($("tf_q").value||"").trim();
  if(!q){ $("tf_list").innerHTML="<span style='color:#bbb'>検索語を入力</span>"; return; }
  try{
    const r=await fetch("/api/dict?q="+encodeURIComponent(q)+"&limit=60");
    const d=await r.json(); tfRender(d.items||[]);
  }catch(e){ $("tf_list").innerHTML="<span style='color:#e23b3b'>検索エラー</span>"; }
}
$("tf_q").addEventListener("input",()=>{ clearTimeout(tfTimer); tfTimer=setTimeout(tfSearch,200); });

// ---- PNG Info ----
let lastPngMeta=null;
function formatMeta(m){
  let s=(m.prompt||"")+"\n";
  s+="Negative prompt: "+(m.negative||"")+"\n";
  let p=[];
  if(m.steps)p.push("Steps: "+m.steps);
  if(m.sampler)p.push("Sampler: "+m.sampler);
  if(m.scheduler)p.push("Schedule: "+m.scheduler);
  if(m.cfg!==undefined)p.push("CFG scale: "+m.cfg);
  if(m.seed!==undefined)p.push("Seed: "+m.seed);
  if(m.width&&m.height)p.push("Size: "+m.width+"x"+m.height);
  if(m.model)p.push("Model: "+m.model);
  s+=p.join(", ");
  if(m.loras&&m.loras.length){ s+="\nLoRA: "+m.loras.map(l=>l.name+":"+l.strength).join(", "); }
  return s;
}
async function handlePng(file){
  if(!file) return;
  $("png-preview").innerHTML="<img src='"+URL.createObjectURL(file)+"'>";
  $("png-status").textContent="読込中..."; $("png-status").className="status busy";
  try{
    const buf=await file.arrayBuffer();
    const r=await fetch("/api/pnginfo",{method:"POST",body:buf});
    const m=await r.json();
    if(m.error||!m.prompt){ lastPngMeta=null; $("png-text").textContent=""; $("png-status").textContent="メタデータが見つかりませんでした"; $("png-status").className="status err"; return; }
    lastPngMeta=m; $("png-text").textContent=formatMeta(m);
    $("png-status").textContent="読込完了。「→ txt2img に送る」で反映できます。"; $("png-status").className="status ok";
  }catch(e){ $("png-status").textContent="エラー: "+e; $("png-status").className="status err"; }
}
const dz=$("dropzone");
["dragenter","dragover"].forEach(e=>dz.addEventListener(e,ev=>{ev.preventDefault();dz.classList.add("over");}));
["dragleave","drop"].forEach(e=>dz.addEventListener(e,ev=>{ev.preventDefault();dz.classList.remove("over");}));
dz.addEventListener("drop",ev=>{ ev.preventDefault(); handlePng(ev.dataTransfer.files[0]); });
dz.addEventListener("click",()=>$("pngfile").click());
$("pngfile").addEventListener("change",ev=>handlePng(ev.target.files[0]));
$("send-t2i").onclick=()=>{ if(!lastPngMeta){ $("png-status").textContent="先にPNGをドロップしてください"; $("png-status").className="status err"; return; } applyMeta(lastPngMeta); showTab("t2i"); setStatus("PNG Infoから設定を反映しました","ok"); saveState(); };
window.addEventListener("dragover",e=>e.preventDefault());
window.addEventListener("drop",e=>e.preventDefault());

// ---- Wildcard tab ----
let WC_NAMES=[], WC_SEL="", WC_OPEN={};
async function loadWildcards(){
  try{ const r=await fetch("/api/wildcards"); WC_NAMES=(await r.json()).names||[]; }catch(e){ WC_NAMES=[]; }
  renderWcList($("wc_search").value||"");
}
function renderWcList(filter){
  const box=$("wc_list"); if(!box) return; box.innerHTML="";
  const f=(filter||"").toLowerCase();
  const matched=WC_NAMES.filter(n=>n.toLowerCase().includes(f));
  const groups={}, roots=[];
  matched.forEach(n=>{ const i=n.indexOf("/"); if(i<0) roots.push(n); else { const g=n.slice(0,i); (groups[g]=groups[g]||[]).push(n); } });
  function itemRow(n,label,indent){
    const d=document.createElement("div"); d.textContent=label;
    d.style.cssText="padding:2px 6px 2px "+(indent?"22px":"6px")+"; cursor:pointer; color:#2563eb; border-radius:4px;"+(n===WC_SEL?"background:#e0e7ff;":"");
    d.onmouseenter=()=>{ if(n!==WC_SEL) d.style.background="#eef2ff"; };
    d.onmouseleave=()=>{ d.style.background=(n===WC_SEL?"#e0e7ff":""); };
    d.onclick=()=>selectWildcard(n);
    box.appendChild(d);
  }
  roots.forEach(n=>itemRow(n,n,false));
  Object.keys(groups).sort().forEach(g=>{
    const open = f!=="" ? true : !!WC_OPEN[g];
    const hdr=document.createElement("div");
    hdr.textContent=(open?"▼ ":"▶ ")+g+"  ("+groups[g].length+")";
    hdr.style.cssText="padding:4px 6px; cursor:pointer; font-weight:600; color:#374151; user-select:none;";
    hdr.onclick=()=>{ WC_OPEN[g]=!open; renderWcList($("wc_search").value||""); };
    box.appendChild(hdr);
    if(open) groups[g].forEach(n=>itemRow(n, n.slice(g.length+1), true));
  });
}
async function selectWildcard(n){
  WC_SEL=n; $("wc_token").value="__"+n+"__"; $("wc_curname").textContent=n;
  renderWcList($("wc_search").value||"");
  try{ const r=await fetch("/api/wildcard?name="+encodeURIComponent(n)); $("wc_editor").value=(await r.json()).content||""; }catch(e){ $("wc_editor").value=""; }
}
function wcStatus(m,cls){ const s=$("wc_status"); s.textContent=m; s.className="status "+(cls||"ok"); setTimeout(()=>{ if(s.textContent===m) s.textContent=""; },2500); }
$("wc_search").addEventListener("input", e=>renderWcList(e.target.value));
$("wc_copy").onclick=()=>{ const t=$("wc_token").value; if(!t)return; navigator.clipboard.writeText(t); wcStatus("コピー: "+t); };
$("wc_insert").onclick=()=>{ const t=$("wc_token").value; if(!t)return; const pe=$("prompt"); pe.value=pe.value.trim()?(pe.value.replace(/\s*$/,"")+", "+t):t; try{saveState();}catch(e){} wcStatus("プロンプトに追加: "+t); };
$("wc_reload").onclick=()=>{ loadWildcards(); if(WC_SEL) selectWildcard(WC_SEL); };
$("wc_save").onclick=async()=>{ const n=$("wc_curname").textContent; if(!n||n==="—"){ wcStatus("ファイル未選択","err"); return; } try{ const r=await fetch("/api/wildcard_save",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name:n,content:$("wc_editor").value})}); const d=await r.json(); wcStatus(d.ok?"保存しました":"保存失敗",d.ok?"ok":"err"); }catch(e){ wcStatus("保存エラー","err"); } };
loadWildcards();

// ---- 最後に生成した設定の表示 ----
let LAST_INFO=null;
async function showLastInfo(path){
  try{
    const r=await fetch("/api/meta?path="+encodeURIComponent(path));
    const m=await r.json();
    if(!m || (!m.prompt && m.seed==null)) return;
    LAST_INFO=m;
    const loras=(m.loras||[]).map(l=>"      "+l.name+" @ "+l.strength).join("\n");
    const L=[];
    L.push("● Prompt\n"+(m.prompt||""));
    if(m.negative) L.push("● Negative\n"+m.negative);
    L.push("● Seed: "+(m.seed!=null?m.seed:"-")+"    Steps: "+(m.steps!=null?m.steps:"-")+"    CFG: "+(m.cfg!=null?m.cfg:"-"));
    L.push("● Sampler: "+(m.sampler||"-")+" / "+(m.scheduler||"-")+"    Size: "+(m.width||"-")+"x"+(m.height||"-")+(m.shift!=null?"    Shift: "+m.shift:""));
    if(m.model) L.push("● Model: "+m.model);
    if(loras) L.push("● LoRA:\n"+loras);
    $("lastinfo").textContent=L.join("\n\n");
    $("lastinfo-card").style.display="block";
  }catch(e){}
}
$("lastinfo-copy").onclick=()=>{ const t=$("lastinfo").textContent; if(t){ navigator.clipboard.writeText(t); } };
$("lastinfo-t2i").onclick=()=>{ if(!LAST_INFO) return; applyMeta(LAST_INFO); showTab("t2i"); setStatus("この設定を t2i に反映しました","ok"); saveState(); };

// ---- 保存形式(PNG/JPG)の選択と保持 ----
function imgFmt(){ const e=document.querySelector('input[name=imgfmt]:checked'); return e?e.value:"png"; }
(function(){
  try{ const f=localStorage.getItem("anima_imgfmt"); if(f){ const r=document.querySelector('input[name=imgfmt][value="'+f+'"]'); if(r) r.checked=true; } }catch(e){}
  document.querySelectorAll('input[name=imgfmt]').forEach(r=>r.addEventListener("change",()=>{ try{ localStorage.setItem("anima_imgfmt", imgFmt()); }catch(e){} }));
})();

// ---- Settings タブ（保存先・ファイル名規則。サーバ側に永続化）----
async function loadSettingsTab(){
  try{ const r=await fetch("/api/settings"); const s=await r.json();
    $("set_outbase").value=s.output_base||"";
    $("set_chars").value=s.prompt_chars||40;
    $("set_fixed").value=s.filename_text||"";
    const rb=document.querySelector('input[name=fnmode][value="'+(s.filename_mode||"none")+'"]'); if(rb) rb.checked=true;
  }catch(e){}
}
$("set_save").onclick=async()=>{
  const mode=(document.querySelector('input[name=fnmode]:checked')||{}).value||"none";
  const body={ output_base:$("set_outbase").value.trim(), filename_mode:mode,
    filename_text:$("set_fixed").value, prompt_chars:parseInt($("set_chars").value)||40 };
  try{
    const r=await fetch("/api/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
    const d=await r.json();
    $("set_status").textContent="保存しました"; $("set_status").className="status ok";
    if(d.dateDir) DATEDIR=d.dateDir;
    const rr=await fetch("/api/recent"); loadRecent((await rr.json()).recent);
  }catch(e){ $("set_status").textContent="保存失敗"; $("set_status").className="status err"; }
};
loadSettingsTab();

// ---- scheduler（ジョブキュー）----
let QDATA={jobs:[],paused:false}, QTIMER=null;
function qEsc(s){ return (s||"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }
async function loadQueue(){ try{ QDATA=await (await fetch("/api/queue")).json(); renderQueue(); }catch(e){} }
function renderQueue(){
  const tb=$("q_rows"); if(!tb) return; tb.innerHTML="";
  const f=($("q_search").value||"").toLowerCase();
  const jobs=(QDATA.jobs||[]).filter(j=>!f||(j.prompt||"").toLowerCase().includes(f));
  $("q_empty").style.display=jobs.length?"none":"block";
  const col={pending:"#888",running:"#2563eb",done:"#16a34a",error:"#dc2626"};
  jobs.forEach(j=>{
    const tr=document.createElement("tr"); tr.style.borderBottom="1px solid var(--line)"; tr.style.verticalAlign="top";
    tr.innerHTML="<td style='padding:6px;font-family:monospace;white-space:nowrap;'>"+j.id+"</td>"
      +"<td>"+j.type+"</td>"
      +"<td style='color:"+(col[j.status]||"#888")+";font-weight:600;'>"+j.status+"</td>"
      +"<td style='word-break:break-word;'>"+qEsc((j.prompt||"").slice(0,240))+"</td>"
      +"<td style='word-break:break-word;color:#999;'>"+qEsc((j.negative||"").slice(0,80))+"</td>"
      +"<td style='white-space:nowrap;'></td>";
    const act=tr.lastChild;
    if(j.status==="done"&&j.image){ const v=document.createElement("button"); v.className="smallbtn"; v.textContent="表示"; v.style.marginRight="4px"; v.onclick=()=>{ $("preview").innerHTML="<img src='/api/image?path="+encodeURIComponent(DATEDIR+"/"+j.image)+"'>"; showTab("t2i"); }; act.appendChild(v); }
    if(j.status!=="running"){ const d=document.createElement("button"); d.className="smallbtn"; d.textContent="×"; d.title="削除"; d.onclick=()=>qAction("delete",j.id); act.appendChild(d); }
    tb.appendChild(tr);
  });
  $("q_pause").textContent=QDATA.paused?"Resume":"Pause";
  $("q_status").textContent="待ち "+jobs.filter(j=>j.status==="pending").length+" / 実行 "+jobs.filter(j=>j.status==="running").length+(QDATA.paused?"（一時停止中）":"");
}
async function qAction(action,id){ try{ QDATA=await (await fetch("/api/queue_action",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({action,id})})).json(); renderQueue(); }catch(e){} }
function startQueuePoll(){ stopQueuePoll(); QTIMER=setInterval(loadQueue,1500); }
function stopQueuePoll(){ if(QTIMER){clearInterval(QTIMER);QTIMER=null;} }
$("q_pause").onclick=()=>qAction(QDATA.paused?"resume":"pause");
$("q_refresh").onclick=loadQueue;
$("q_clear").onclick=()=>{ if(confirm("実行中以外のジョブを全て削除しますか？")) qAction("clear"); };
$("q_cleardone").onclick=()=>qAction("clear_done");
$("q_search").addEventListener("input",renderQueue);
$("q_export").onclick=async()=>{ const d=await (await fetch("/api/queue_export")).json(); const b=new Blob([JSON.stringify(d,null,2)],{type:"application/json"}); const a=document.createElement("a"); a.href=URL.createObjectURL(b); a.download="anima_queue.json"; a.click(); };
$("q_import").onclick=()=>$("q_import_file").click();
$("q_import_file").addEventListener("change",async ev=>{ const f=ev.target.files[0]; if(!f)return; let d; try{ d=JSON.parse(await f.text()); }catch(e){ return; } await fetch("/api/queue_import",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({jobs:d.jobs||d})}); ev.target.value=""; loadQueue(); });

/* ---- danbooru タグ補完（入力中ドロップダウン） ---- */
(function(){
  var CSS=document.createElement("style");
  CSS.textContent=".tagac{position:fixed;z-index:99999;background:#fff;border:1px solid #cbd2dc;border-radius:6px;box-shadow:0 6px 20px rgba(0,0,0,.18);max-height:300px;overflow:auto;font-size:13px;min-width:240px;}"
   +".tagac-item{display:flex;align-items:center;gap:8px;padding:5px 10px;cursor:pointer;white-space:nowrap;}"
   +".tagac-item.sel,.tagac-item:hover{background:#eef3ff;}"
   +".tagac-name{font-weight:600;}.tagac-alias{color:#999;font-size:11px;}"
   +".tagac-count{color:#aab;font-size:11px;margin-left:auto;padding-left:12px;}";
  document.head.appendChild(CSS);
  var CAT={0:"#2563eb",1:"#dc2626",3:"#9333ea",4:"#16a34a",5:"#d97706"};
  var box=null,items=[],sel=-1,target=null,tStart=0,tEnd=0,tmr=null;
  function close(){ if(box){box.remove();box=null;} items=[];sel=-1; }
  function token(ta){ var v=ta.value,c=ta.selectionStart,s=c; while(s>0 && v[s-1]!=="," && v[s-1]!=="\n") s--; return {start:s,end:c,text:v.slice(s,c).replace(/^\s+/,"")}; }
  function fmt(name,cat){ var t=name.replace(/_/g," ").replace(/([()])/g,"\\$1"); return cat===1?("@"+t):t; }
  function sc(n){ return n>=1000000?(Math.round(n/1e5)/10+"M"):(n>=1000?(Math.round(n/1000)+"k"):(""+n)); }
  async function q(ta){ var t=token(ta),s=t.text.trim(); if(s.length<1){close();return;} target=ta;tStart=t.start;tEnd=t.end; var d; try{ d=await (await fetch("/api/tags?q="+encodeURIComponent(s))).json(); }catch(e){return;} items=d.tags||[]; if(!items.length){close();return;} render(ta); }
  function render(ta){ if(box){box.remove();} box=document.createElement("div"); box.className="tagac";
    items.forEach(function(it,i){ var row=document.createElement("div"); row.className="tagac-item";
      var nm=it.name.replace(/_/g," "), al=(it.match&&it.match!==it.name)?(" <span class='tagac-alias'>← "+it.match.replace(/_/g," ")+"</span>"):"";
      row.innerHTML="<span class='tagac-name' style='color:"+(CAT[it.cat]||"#444")+"'>"+nm+"</span>"+al+"<span class='tagac-count'>"+sc(it.count)+"</span>";
      row.onmousedown=function(e){ e.preventDefault(); pick(i); };
      box.appendChild(row); });
    document.body.appendChild(box);
    var r=ta.getBoundingClientRect(), vw=window.innerWidth, vh=window.innerHeight;
    var w=Math.max(r.width,240), left=Math.max(8, Math.min(r.left, vw-w-8));
    var below=vh-r.bottom-8, above=r.top-8, useBelow=(below>=240||below>=above);
    box.style.cssText="position:fixed;z-index:99999;background:#fff;border:1px solid #cbd2dc;border-radius:6px;box-shadow:0 6px 20px rgba(0,0,0,.2);overflow:auto;font-size:13px;left:"+Math.round(left)+"px;width:"+w+"px;max-height:"+Math.round(Math.max(140,Math.min(360,useBelow?below:above)))+"px;";
    if(useBelow){ box.style.top=Math.round(r.bottom+2)+"px"; } else { box.style.bottom=Math.round(vh-r.top+2)+"px"; }
    sel=-1; }
  function pick(i){ if(i<0||i>=items.length||!target)return; var it=items[i],v=target.value,lead=v.slice(tStart).match(/^\s*/)[0],before=v.slice(0,tStart)+lead+fmt(it.name,it.cat)+", ",after=v.slice(tEnd);
    target.value=before+after; var p=before.length; target.selectionStart=target.selectionEnd=p; close(); target.dispatchEvent(new Event("input",{bubbles:true})); target.focus(); }
  function hi(){ if(box)[].forEach.call(box.children,function(c,i){c.classList.toggle("sel",i===sel);}); if(box&&sel>=0)box.children[sel].scrollIntoView({block:"nearest"}); }
  function key(e){ if(!box)return; if(e.key==="ArrowDown"){e.preventDefault();sel=Math.min(sel+1,items.length-1);hi();}
    else if(e.key==="ArrowUp"){e.preventDefault();sel=Math.max(sel-1,0);hi();}
    else if(e.key==="Enter"||e.key==="Tab"){ if(sel>=0){e.preventDefault();pick(sel);} else if(e.key==="Tab"&&items.length){e.preventDefault();pick(0);} }
    else if(e.key==="Escape"){close();} }
  function attach(ta){ if(!ta)return; ta.addEventListener("input",function(){clearTimeout(tmr);tmr=setTimeout(function(){q(ta);},140);}); ta.addEventListener("keydown",key); ta.addEventListener("blur",function(){setTimeout(close,150);}); }
  ["prompt","negative","ip_prompt","ip_negative","ad_prompt","mp_list"].forEach(function(id){ attach(document.getElementById(id)); });
})();

// ---- Tagger（PixAI）画像→タグ抽出＋その場で試し生成 ----
let tgImageData=null;
bindSlider("tg_thr_r","tg_thr");
function tgSetRef(dataurl){ tgImageData=dataurl; $("tg_ref").innerHTML="<img src='"+dataurl+"' style='max-width:100%;max-height:360px;border-radius:6px'>"; }
function tgHandleFile(file){ if(!file)return; const rd=new FileReader(); rd.onload=()=>{ tgSetRef(rd.result); tgRun(); }; rd.readAsDataURL(file); }
const tgd=$("tg_drop");
["dragenter","dragover"].forEach(e=>tgd.addEventListener(e,ev=>{ev.preventDefault();tgd.style.borderColor="#3b82f6";}));
["dragleave","drop"].forEach(e=>tgd.addEventListener(e,ev=>{ev.preventDefault();tgd.style.borderColor="";}));
tgd.addEventListener("drop",ev=>{ev.preventDefault();tgHandleFile(ev.dataTransfer.files[0]);});
tgd.addEventListener("click",()=>$("tg_file").click());
$("tg_file").addEventListener("change",ev=>tgHandleFile(ev.target.files[0]));
async function tgRun(){
  if(!tgImageData){ $("tg_status").textContent="先に画像を選んでください"; $("tg_status").className="status err"; return; }
  $("tg_status").textContent="抽出中...（初回はモデルDLで数分）"; $("tg_status").className="status busy";
  try{
    const d=await (await fetch("/api/interrogate",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({image_b64:tgImageData, threshold:parseFloat($("tg_thr").value)})})).json();
    if(d.error){ $("tg_status").textContent="エラー: "+d.error; $("tg_status").className="status err"; return; }
    $("tg_comma").value=d.comma||""; $("tg_cat").value=d.categories||"";
    $("tg_status").textContent="抽出完了（"+(d.count||0)+"タグ）"; $("tg_status").className="status ok";
  }catch(e){ $("tg_status").textContent="通信エラー: "+e; $("tg_status").className="status err"; }
}
$("tg_run").onclick=tgRun;
let _tgT=null; $("tg_thr").addEventListener("input",()=>{ if(tgImageData){ clearTimeout(_tgT); _tgT=setTimeout(tgRun,500); } });
$("tg_insert").onclick=()=>{ const t=$("tg_comma").value.trim(); if(!t)return; $("prompt").value=t; $("pc").textContent=t.length; if(typeof autoGrow==="function") autoGrow($("prompt")); showTab("t2i"); setStatus("Taggerのタグをpromptに入れました","ok"); saveState(); };
$("tg_gen").onclick=async()=>{
  const t=$("tg_comma").value.trim(); if(!t){ $("tg_gen_status").textContent="カンマ出力が空です"; $("tg_gen_status").className="status err"; return; }
  const btn=$("tg_gen"); btn.disabled=true; $("tg_gen_status").textContent="生成中...（今のt2i設定を使用）"; $("tg_gen_status").className="status busy";
  try{
    const body=buildT2IBody(); body.prompt=t; body.batch_count=1; body.batch_size=1;
    const d=await (await fetch("/api/enqueue",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})).json();
    const j=await pollJob(d.id, jj=>{ $("tg_gen_status").textContent=(jj.status==="running"?"生成中...":"キュー待ち..."); $("tg_gen_status").className="status busy"; });
    if(j.status==="error"){ $("tg_gen_status").textContent="エラー: "+j.error; $("tg_gen_status").className="status err"; }
    else{ const last=j.images[j.images.length-1]; $("tg_gen_prev").innerHTML="<img src='/api/image?path="+encodeURIComponent(last)+"' style='max-width:100%;max-height:360px;border-radius:6px'>"; $("tg_gen_status").textContent="完了 seed="+j.seed; $("tg_gen_status").className="status ok"; const rr=await fetch("/api/recent"); loadRecent((await rr.json()).recent); }
  }catch(e){ $("tg_gen_status").textContent="通信エラー: "+e; $("tg_gen_status").className="status err"; }
  btn.disabled=false;
};

init();
</script>
</body>
</html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if ctype.startswith("text/html"):
            self.send_header("Cache-Control", "no-store, must-revalidate")  # 常に最新JSを読む
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/" or u.path == "/index.html":
                self._send(200, "text/html; charset=utf-8", HTML.encode("utf-8"))
            elif u.path == "/api/init":
                cl = comfy_lists()
                models = cl.get("models") or []
                vaes = cl.get("vaes") or []
                clips = cl.get("clips") or []
                self._json({"loras": cl.get("loras") or [], "models": models,
                            "samplers": cl.get("samplers") or ["er_sde"],
                            "schedulers": cl.get("schedulers") or ["simple"],
                            "vaes": vaes, "clips": clips,
                            "vae": _pick(vaes, "qwen", "vae") or VAE_DEFAULT,
                            "clip": _pick(clips, "qwen") or CLIP_DEFAULT,
                            "model_default": _pick(models, "anima") or (models[0] if models else ""),
                            "controlnets": cl.get("controlnets") or [], "upscalers": cl.get("upscalers") or [],
                            "adetailers": cl.get("adetailers") or [],
                            "recent": [os.path.basename(f) for f in recent_images()],
                            "dateDir": date_dir()})
            elif u.path == "/api/refresh":
                cl = comfy_lists()
                self._json({"models": cl.get("models") or [], "loras": cl.get("loras") or [],
                            "controlnets": cl.get("controlnets") or [], "upscalers": cl.get("upscalers") or [],
                            "adetailers": cl.get("adetailers") or [],
                            "vaes": cl.get("vaes") or [], "clips": cl.get("clips") or []})
            elif u.path == "/api/recent":
                self._json({"recent": [os.path.basename(f) for f in recent_images()]})
            elif u.path == "/api/tags":
                res = search_tags(q.get("q", [""])[0], 20)
                self._json({"tags": [{"name": n, "cat": c, "count": cnt, "match": m} for (n, c, cnt, m) in res]})
            elif u.path == "/api/dict":
                res = search_dict(q.get("q", [""])[0], int(q.get("limit", ["60"])[0]))
                self._json({"items": [{"t": e.get("t"), "j": e.get("j"), "p": e.get("p"), "c": e.get("c")} for e in res]})
            elif u.path == "/api/image":
                path = q.get("path", [""])[0]
                if not os.path.abspath(path).startswith(os.path.abspath(out_base())) or not os.path.isfile(path):
                    self._send(404, "text/plain", b"not found"); return
                ctype = "image/jpeg" if path.lower().endswith((".jpg", ".jpeg")) else "image/png"
                with open(path, "rb") as fh:
                    self._send(200, ctype, fh.read())
            elif u.path == "/api/meta":
                path = q.get("path", [""])[0]
                if not os.path.isfile(path): self._json({}); return
                self._json(read_meta(path))
            elif u.path == "/api/wildcards":
                self._json({"names": list_wildcard_names()})
            elif u.path == "/api/wildcard":
                nm = q.get("name", [""])[0]
                self._json({"name": nm, "content": read_wildcard_text(nm)})
            elif u.path == "/api/settings":
                self._json(dict(SETTINGS))
            elif u.path == "/api/queue":
                self._json(queue_summary())
            elif u.path == "/api/job":
                self._json(find_job(q.get("id", [""])[0]))
            elif u.path == "/api/queue_export":
                with QLOCK:
                    self._json({"jobs": [j["params"] for j in QJOBS]})
            else:
                self._send(404, "text/plain", b"404")
        except Exception as ex:
            self._json({"error": str(ex)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        ln = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(ln) if ln else b""
        try:
            if u.path == "/api/generate":
                p = json.loads(raw.decode("utf-8") or "{}")
                prepare_params(p)
                imgs, seed = generate(p)
                self._json({"ok": True, "images": imgs, "seed": seed})
            elif u.path == "/api/enqueue":
                p = json.loads(raw.decode("utf-8") or "{}")
                prepare_params(p)
                self._json({"id": enqueue_job(p)})
            elif u.path == "/api/translate":
                p = json.loads(raw.decode("utf-8") or "{}")
                self._json({"text": translate_text(p.get("text", ""), p.get("mode", "tag"))})
            elif u.path == "/api/interrogate":
                p = json.loads(raw.decode("utf-8") or "{}")
                try:
                    import tagger_pixai
                    b = p.get("image_b64") or ""
                    if "," in b:
                        b = b.split(",", 1)[1]
                    img = Image.open(BytesIO(base64.b64decode(b)))
                    res = tagger_pixai.analyze(img, threshold=float(p.get("threshold", 0.35)), anima=True)
                    self._json(res)
                except Exception as ex:
                    import traceback
                    traceback.print_exc()
                    self._json({"error": str(ex)})
            elif u.path == "/api/queue_action":
                d = json.loads(raw.decode("utf-8") or "{}")
                queue_action(d.get("action", ""), d.get("id"))
                self._json(queue_summary())
            elif u.path == "/api/queue_import":
                d = json.loads(raw.decode("utf-8") or "{}")
                ids = [enqueue_job(prepare_params(jp)) for jp in (d.get("jobs") or [])]
                self._json({"ids": ids})
            elif u.path == "/api/pnginfo":
                if Image is None:
                    self._json({"error": "PIL未利用"}); return
                self._json(_meta_from_image(Image.open(BytesIO(raw))))
            elif u.path == "/api/meta":
                p = json.loads(raw.decode("utf-8") or "{}")
                self._json(read_meta(p.get("path", "")))
            elif u.path == "/api/wildcard_save":
                p = json.loads(raw.decode("utf-8") or "{}")
                self._json({"ok": save_wildcard_text(p.get("name", ""), p.get("content", ""))})
            elif u.path == "/api/settings":
                p = json.loads(raw.decode("utf-8") or "{}")
                save_settings(p)
                self._json({"ok": True, "settings": dict(SETTINGS), "dateDir": date_dir()})
            else:
                self._send(404, "text/plain", b"404")
        except Exception as ex:
            self._json({"error": str(ex)}, 500)


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # 二重起動時は黙って同居せず明確にエラーにする


def main():
    ensure_comfy()
    threading.Thread(target=_queue_worker, daemon=True).start()
    srv = ThreadingServer(("127.0.0.1", PORT), Handler)
    url = "http://127.0.0.1:%d" % PORT
    print("[WebUI] Anima WebUI: " + url + "  (ブラウザを開きます)")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
