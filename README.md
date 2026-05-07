# Meeting Minutes Web App

Gemini API を使って、会議や商談の音声からリアルタイム文字起こしと構造化議事録を作る Web アプリです。

## できること

- `画面共有モード`: Teams / Zoom / Meet の相手音声を取り込みやすい
- `マイクモード`: 対面会議や単純録音向け
- `Windows 仮想オーディオモード`: VB-CABLE などで相手音声を安定取得
- `録音・画面収録アップロード`: MP4 / MOV / M4A / MP3 / WAV などに対応
- `リアルタイム文字起こし`: デフォルト ON
- `長時間対応`: 大きい録音ファイルは自動分割して順次文字起こし
- `議事録生成`: `議事録 / 要点 / 決定事項 / ToDo / 次回までの宿題`
- `学習保存`: 修正後に一括コピーすると学習データとして保存

## 画面の流れ

1. 入力モードを選ぶ
2. 必要なら `事前メモ` に会議目的や参加者を入れる
3. 録音開始またはファイルアップロード
4. 文字起こしを確認
5. `議事録を生成`
6. 必要なら編集
7. `議事録を一括コピー`

`議事録を一括コピー` を押すと、コピーと学習保存が両方実行されます。

## 長時間ファイルについて

- アプリ側のファイル上限はデフォルトで `10GB`
- 長時間の録音や画面収録はサーバー側で自動分割して処理
- そのため、大きなファイルでも 1 回ずつ順番に文字起こしできます

ただし、実運用上は Cloud Run のタイムアウト、回線速度、課金に依存します。Cloud Run では `--timeout=3600` を付ける前提で使うのが安全です。

## Windows で相手音声を安定取得する方法

Windows では仮想オーディオデバイスの利用がかなり重要です。詳細は [WINDOWS_VIRTUAL_AUDIO.md](WINDOWS_VIRTUAL_AUDIO.md) を参照してください。

要点だけ書くと:

- `VB-CABLE` または同等の仮想オーディオを入れる
- 会議アプリの出力先をその仮想デバイスにする
- このアプリでは `Teamsデスクトップ用` のような仮想入力モードを選ぶ
- 自分の声が必要なら追加でマイクも選ぶ

## ローカル起動

### 前提

- Python 3.11 推奨
- Gemini API キー
- GCP を使う場合は Application Default Credentials または Cloud Run 実行権限

### 1. 環境変数

`.env.example` をコピーして `.env` を作成します。

```bash
cp .env.example .env
```

最低限必要なのは:

- `GEMINI_API_KEY`
- `AUTH_USER`
- `AUTH_PASS_HASH`
- `SESSION_SECRET`
- `GCS_BUCKET`

テンプレートの初期ログイン情報は `admin / admin` です。
このまま公開運用はせず、必ず自分用に変更してください。

パスワードハッシュの作り方:

```bash
printf %s 'your-password' | shasum -a 256
```

例えば `my-secret-pass` に変えるなら、`.env` は次のようにします。

```env
AUTH_USER=admin
AUTH_PASS_HASH=<shasum -a 256 の結果>
```

### 2. 起動

Mac / Linux:

```bash
bash start.sh
```

Windows:

```bat
start.bat
```

ブラウザで `http://localhost:8080` を開きます。

## Cloud Run デプロイ

概要は [NOTE_PUBLISHING_GUIDE.md](NOTE_PUBLISHING_GUIDE.md) にまとめています。note 本文にもそのまま転用できます。

最短の流れ:

1. GCP プロジェクト作成
2. API 有効化
3. Artifact Registry 作成
4. Cloud Storage バケット作成
5. Secret Manager に各シークレット作成
6. Cloud Run 実行サービスアカウントへ Secret 参照権限付与
7. `gcloud builds submit`
8. `gcloud run deploy`
9. URL へ `curl -I -L` して公開確認

実検証では、Cloud Build と Cloud Run デプロイ自体はそのまま通りました。  
一方で、GCP 組織のポリシーによっては `--allow-unauthenticated` だけでは公開 IAM が付かず、URL が `403` になる場合があります。その場合は `allUsers` に `roles/run.invoker` を付けるか、組織ポリシーのない個人プロジェクトでデプロイしてください。

## 主要な環境変数

| 変数 | 用途 |
|---|---|
| `GEMINI_API_KEY` | Gemini API キー |
| `GCS_BUCKET` | 学習データとキャッシュの保存先 |
| `AUTH_USER` | ログイン ID |
| `AUTH_PASS_HASH` | SHA-256 パスワードハッシュ |
| `SESSION_SECRET` | セッション署名キー |
| `TRANSCRIPT_CACHE_PREFIX` | 文字起こしキャッシュの prefix |
| `MINUTES_CACHE_PREFIX` | 議事録キャッシュの prefix |
| `ARCHIVE_AUDIO` | 元音声の保管有無 |

## 学習データについて

一括コピー時に、以下が Cloud Storage に保存されます。

- 文字起こし要約
- 修正前の生成結果
- 修正後の議事録
- セクション差分
- 変更率

これにより、直近の記録例を few-shot として次回生成に再利用します。

## 注意

- 音声と文字起こしには機密情報が含まれる可能性があります
- 公開用途では自分の GCP / Gemini 環境で動かしてください
- 企業利用では利用規約、社内規程、録音同意の扱いを確認してください
