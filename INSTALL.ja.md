# StrideAtlas MCP のインストールと権限の設定

[日本語トップ](README.ja.md) · [権限を変更する](#権限を変更する) · [トラブルシューティング](#うまくいかないとき) · [中文](INSTALL.md) · [English](INSTALL.md#english-setup)

まず、普段使っている AI から直近のアクティビティを 1 件取得してみましょう。すでに読み取りができる方は、[権限の設定](#権限を変更する)に進んでください。

## ログインする前に

StrideAtlas MCP は Garmin の公式サービスではありません。非公式の `garminconnect` ライブラリを使って通信します。Garmin の Personal API とは利用条件が異なります。お住まいの地域とサービスの[利用条件](NOTICE.md)を確認し、アクセスが制限されたらリクエストを止めてください。国際版アカウントでの動作は未検証です。

- AI クライアントとはパソコン上で標準入出力（stdio）を通じて通信します。実際の記録を取得するには Garmin への接続が必要です。
- 回答が短くても、AI サービスの提供元には健康情報、位置情報、デバイス識別子などが渡る可能性があります。データの保存や利用に関する設定を確認し、信頼できるクライアントでのみ使ってください。
- パスワードと認証コードは本人が手元の画面で入力します。AI に入力を代行させたり、画面を撮影させたりしないでください。トークンもチャットやクライアント設定に貼り付けないでください。
- `~/.garmin-mcp-cn/` 内のトークンや保存データはアプリ側で暗号化されません。共有アカウントや共有フォルダーを避け、バックアップも保護してください。

## 1. インストール先を確認する

AI クライアントを使うパソコンに Python 3.12～3.14、`venv`、`pip` を用意します。[ソース ZIP](https://github.com/HarryLi-7/strideatlas-mcp/releases/download/v0.1.0rc4/strideatlas-mcp-0.1.0rc4-source.zip) を新しいフォルダーに展開し、`install.py`、`INSTALL.md`、`pyproject.toml`、`src/garmin_mcp_cn/` がそろった場所でターミナルを開きます。`.whl` だけではこの手順のインストーラーを使えません。

以下の `python` は、環境に合わせて macOS なら `python3.14`、Windows なら `py -3.13` などに置き換えてください。

```sh
python -I install.py
```

`status` が `plan` または `installed` なら、バージョン、`executable` のパス、`client_changes=false`、`access=read-only` を確認します。初回は依存パッケージをダウンロードし、ユーザー専用の仮想環境を作成します。内容を確認してから次を実行します。

```sh
python -I install.py --apply
```

終了コードが 0 で `status=ready`、`checked.source=synthetic` なら、模擬データによる動作確認が完了しています。クライアントの設定はまだ変わっていません。

以降の **`APP` は `executable` に表示された実行ファイルの絶対パス**です。空白を含むパスは引用符で囲みます。例：macOS では `"/path/to/strideatlas-mcp" doctor`、Windows PowerShell では `& "C:\path\to\strideatlas-mcp.exe" doctor`。

## 2. 本人がログインする

`next_step` が `verify --online` の場合は、本人の同意を得て先に接続を確認します。成功すれば再ログインは不要です。初回は次を実行してください。

```text
APP setup --gui
```

アカウントの登録地域を選びます。画面が開かない場合は、自分で操作できるターミナルで `APP setup` を実行します。中国本土は `cn`、国際版は `global` です。読み取りだけならウォッチの選択時に `0` を入力できます。

通信を許可したら、接続を確認します。

```text
APP verify --online
```

`status=ok` と `source=account` が表示されれば、実際のアカウントからデバイス一覧を取得できています。別のアカウントを使う場合は `APP --profile second setup --gui` のように、設定や承認も含む各コマンドで `APP` の直後に同じ `--profile second` を指定します。

## 3. AI クライアントに接続する

OpenCode の例です。

```text
APP config opencode
```

利用するクライアントに合わせて `opencode` を `claude-desktop`、`cursor`、`vscode`、`codex`、`claude-code`、`generic` に置き換えます。`config` は設定案を表示するだけです。

1. 適用範囲と既存の `garmin` 設定を確認し、本人の同意を得て設定を非公開の場所にバックアップします。他のサービスは変更しません。
2. JSON の場合は `garmin` の項目だけを追加します。OpenCode V2 では `mcp.servers.garmin` の `protocol: legacy` を残します。`argv` の場合はクライアントのヘルプで適用範囲を確認し、引数を順に渡します。Codex では全体に適用される場合があります。Claude Code では対象のプロジェクトで実行します。
3. 必要に応じてクライアントを再読み込みします。本人の同意を得て、`garmin` の `get_activities` を `{"limit":1}` で呼び出し、直近の記録を確認します。空の一覧が返った場合は手元のウォッチを同期してください。

## 権限を変更する

同じアカウントを使う他のサービスを停止します。クライアントの `garmin` 設定で実行ファイルと `--profile` の指定を残し、`serve` 以降の引数だけを変更して再読み込みしてください。書き込みとローカル保存は試験的な機能です。

| 用途 | `serve` 以降の引数 | ツール数 |
| --- | --- | ---: |
| 読み取り | `["serve"]` | 40 |
| 読み取りと書き込み | `["serve", "--allow-write"]` | 44 |
| 読み取りとローカル保存 | `["serve", "--archive"]` | 44 |
| すべて | `["serve", "--allow-write", "--archive"]` | 48 |

初期プロファイルで書き込みを有効にする例は `["--profile", "default", "serve", "--allow-write"]` です。権限を外すには該当する引数を削除します。`APP verify` が確認するのは読み取り機能です。追加したツールはクライアントで確認してください。

### 書き込みの承認

最初にウォッチの選択をスキップした場合は、サービスを停止して `APP device` で選択します。`--allow-write` でワークアウト管理、日程登録、シューズ管理、完了したアクティビティの情報編集が使えます。

1. 既定の `dry_run=true` で変更点を確認します。実行する場合は `dry_run=false` とその操作専用の `operation_id` で申請します。
2. `approval_required` が返ったらサービスを起動したまま、別のターミナルで本人が `APP approve CODE` を実行します。`CODE` は今回の承認コードです。同じプロファイルでツール、引数、ウォッチを確認し、問題がなければ `YES` と入力します。AI に承認を任せないでください。
3. 申請から 5 分以内に、同じ `operation_id` とまったく同じ引数で再実行します。承認は 1 回限りです。内容の異なる申請を出すと以前の申請は置き換わります。タイムアウトしたら、再試行の前に Garmin Connect で結果を確認してください。

### 元ファイルをパソコンに保存する

[FIT SDK のライセンス](NOTICE.md)を確認してから、ソースのルートで **`APP` と同じ仮想環境の Python** を使います。インストーラーを使った場合は `APP` と同じフォルダーにある `python`（Windows は `python.exe`）の絶対パスを指定します。

```sh
python -m pip install ".[archive]"
```

`--archive` を追加すると、元の ZIP/FIT、アクティビティの詳細、健康記録を保存できます。差分同期は既定でプレビューです。個別の保存操作では、書き込み用の承認を経ずに位置情報などを含むファイルが作成されます。機能を無効にしても既存のファイルは残ります。

## うまくいかないとき

- `sign_in_required`：プロファイルと登録地域を確認し、本人がログインします。
- `profile_busy`：同じアカウントを使っている処理が終わるまで待ちます。`rate_limited` の場合はリクエストを停止します。
- `connection_failed`、`timeout`：ネットワークを確認します。`APP doctor` でローカル環境を確認できます。
- `unsafe_profile`、`incomplete_profile`：作業を中断します。トークンを読み出したり、移動・削除したりしないでください。
- Windows で RC4 のコマンドが見つからない場合は、上記の独立した仮想環境を使ってください。システム全体にインストールした Python 向けの修正は `main` にあります。

更新時は旧環境を残し、新しい仮想環境で動作を確認してからプログラムのパスを切り替えます。元に戻す場合は以前のパスに戻します。利用をやめる場合はクライアントの `garmin` 設定を無効にします。`APP logout` は選択したプロファイルのローカルトークンを削除します。クラウド側のセッションとローカル保存済みのデータは残ります。

[不具合の報告](https://github.com/HarryLi-7/strideatlas-mcp/issues)には、可能な限り `APP demo` の模擬データを使ってください。実際の記録、ログ、画面の画像、デバイス番号、認証情報は公開せず、セキュリティ上の問題は管理者に非公開で連絡してください。
