# Anima Yofu WebUI (demo)

ComfyUI バックエンド + 自作 Web UI（単一ファイル）。Google Colab から raw 取得して起動する demo 配信用リポジトリ。

## 構成
- `anima_webui.py` — 本体（HTTPサーバ + UI）
- `tags/anima_dict.json` — 日本語訳つきタグ辞書（TagFinder / 大辞典・post_count>=500, 20,756件）

## Colab
`Anima_Colab_demo.ipynb` のセル4が本リポジトリの raw からこの2ファイルを取得する。
翻訳機能（日本語→英語タグ）は OpenAI 互換 API キーを Colab の #@param で渡す。
