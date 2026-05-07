# note 用公開ガイド

このファイルは、そのまま note 記事の骨子として使う想定です。

## 記事タイトル案

- 会議音声から議事録を自動生成する Web アプリを作った
- Teams / Zoom / Meet の会話を議事録化する Gemini アプリの作り方
- GCP にデプロイして使う議事録 Web アプリを公開します

## 記事の流れ

1. 何を作ったか
2. どんな場面で便利か
3. 機能紹介
4. Windows で相手音声を取るコツ
5. ローカル起動方法
6. GCP デプロイ手順
7. 想定コスト
8. カスタマイズ例

## 機能紹介に書く内容

- 画面共有モード
- マイクモード
- Windows 仮想オーディオモード
- 録音ファイル / 画面収録アップロード
- 長時間ファイルの自動分割処理
- リアルタイム文字起こし
- 議事録 / 要点 / 決定事項 / ToDo / 次回までの宿題
- 一括コピーで学習保存

## GCP デプロイ手順

### 1. プロジェクト作成

```bash
gcloud projects create <your-project-id>
gcloud config set project <your-project-id>
```

### 2. API を有効化

```bash
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  storage.googleapis.com
```

### 3. Artifact Registry

```bash
gcloud artifacts repositories create meeting-minutes-webapp \
  --repository-format=docker \
  --location=asia-northeast1
```

### 4. Cloud Storage バケット

```bash
gcloud storage buckets create gs://<your-bucket-name> --location=asia-northeast1
```

### 5. Secret Manager

```bash
printf %s '<your-gemini-api-key>' | gcloud secrets create gemini-api-key --data-file=-
printf %s 'admin' | gcloud secrets create auth-user --data-file=-
printf %s '<sha256-password-hash>' | gcloud secrets create auth-pass-hash --data-file=-
printf %s '<random-session-secret>' | gcloud secrets create session-secret --data-file=-
```

テンプレートの初期値は `admin / admin` で試せるようにしておき、note 本文では「利用前に必ず変更」と書いておくのが無難です。

`admin` の SHA-256 は次で作れます。

```bash
printf %s 'admin' | shasum -a 256
```

既存 secret を更新する場合:

```bash
printf %s '<new-value>' | gcloud secrets versions add auth-user --data-file=-
```

### 6. Cloud Run 実行サービスアカウントに Secret 参照権限を付与

まず project number を確認します。

```bash
gcloud projects describe <your-project-id> --format='value(projectNumber)'
```

次に、表示された project number を使って `PROJECT_NUMBER-compute@developer.gserviceaccount.com` に権限を付けます。

```bash
gcloud projects add-iam-policy-binding <your-project-id> \
  --member="serviceAccount:<project-number>-compute@developer.gserviceaccount.com" \
  --role="roles/secretmanager.secretAccessor"
```

### 7. Cloud Build

```bash
gcloud builds submit \
  --tag asia-northeast1-docker.pkg.dev/<your-project-id>/meeting-minutes-webapp/app:v1
```

### 8. Cloud Run デプロイ

```bash
gcloud run deploy meeting-minutes-webapp \
  --image=asia-northeast1-docker.pkg.dev/<your-project-id>/meeting-minutes-webapp/app:v1 \
  --region=asia-northeast1 \
  --platform=managed \
  --allow-unauthenticated \
  --memory=512Mi \
  --cpu=1 \
  --min-instances=0 \
  --max-instances=2 \
  --concurrency=20 \
  --timeout=3600 \
  --set-secrets=GEMINI_API_KEY=gemini-api-key:latest,AUTH_USER=auth-user:latest,AUTH_PASS_HASH=auth-pass-hash:latest,SESSION_SECRET=session-secret:latest \
  --set-env-vars=GCS_BUCKET=<your-bucket-name>,ARCHIVE_AUDIO=1,AUDIO_ARCHIVE_PREFIX=audio_archive
```

### 9. 公開 URL を確認

```bash
curl -I -L https://<your-service-url>
```

`HTTP 200` なら公開アクセスまで通っています。`HTTP 403` の場合は、`--allow-unauthenticated` だけで公開 IAM が付かなかった可能性があります。

```bash
gcloud run services add-iam-policy-binding meeting-minutes-webapp \
  --region=asia-northeast1 \
  --member=allUsers \
  --role=roles/run.invoker
```

それでも `allUsers` 付与が失敗する場合は、組織ポリシーで公開 Cloud Run が禁止されています。会社の GCP 組織配下ではこの制限が入っていることがあるので、その場合は以下のどちらかです。

- 個人プロジェクトや制限のないプロジェクトでデプロイする
- 公開ではなく、認証付きアクセス前提で運用する

## 長時間ファイルについて note に書くこと

- アプリ側は大きい録音ファイルを自動で分割して順次文字起こしする
- そのため 1 回のプロンプト長に依存しにくい
- ただし実運用では Cloud Run のタイムアウト、回線、課金は別に考える必要がある

## コスト感

- 文字起こし: 使い方次第だが軽量
- Cloud Run: 少人数運用なら小さい
- Cloud Storage: キャッシュと学習データ分だけ

## Windows 相手音声の説明に書くこと

- ここが一番詰まりやすい
- `VB-CABLE` などの仮想オーディオを使うと安定する
- ブラウザ共有が不安定な場合は、画面収録して後からアップロードでも十分使える

## 販売時の補足

- コード販売ではなく「テンプレート + 解説」の位置づけにする
- API キーや GCP は購入者自身の環境で設定してもらう
- 企業利用時は録音同意や情報管理ルールを確認してもらう
