# むに / Muni

むには、ローカルLLMを使って自分のPC上で動かせるDiscordペットBotです。

呼ぶと返事をしたり、たまに会話へ勝手に混ざったり、
サーバーで使われる言葉を少しずつ覚えたりします。

AIアシスタントというより、
Discordに住み着くちょっとアホなペットを目指しています。

## Features

- Ollamaを利用したローカルLLMとの会話
- Bot名またはメンションへの短い返答
- Discordの短文会話に合わせたペット人格
- チャンネルごとの軽量な語彙学習
- 「覚えて」「忘れて」によるチャンネル単位の簡易記憶
- 指定チャンネルへの低確率な自発乱入
- /乱入 または !乱入 による乱入設定
- 指定ゲームの起動中にLLMと自発乱入を休止するGAME MODE
- GAME MODE移行時のOllamaモデルアンロード
- 通常時の keep_alive=1m
- SQLiteによるローカル保存
- 外部LLM API、Web検索、Embedding、Vector DBを使わない構成

## 必要環境

- Windows（主対象）
- Python 3.11以上
- Ollama
- Discordアカウント
- Botを追加できるDiscordサーバー

Pythonパッケージは requirements.txt にまとまっています。LLMを使うときは、Ollamaが動作するPCでBotを起動してください。

## クイックスタート

### 1. Clone

リポジトリ名をローカルでは muni-discord-bot としてcloneします。

~~~powershell
git clone https://github.com/ThatstuFFF/Muni-discord_bot.git muni-discord-bot
cd muni-discord-bot
~~~

### 2. Discord Botを作成

[Discord Developer Portal](https://discord.com/developers/applications) で次の順に設定します。

1. New ApplicationでApplicationを作成
2. BotページでBotを作成し、Tokenを発行
3. Botページの Privileged Gateway Intents で Message Content Intent をON
4. OAuth2 → URL GeneratorでScopesに bot と applications.commands を選択
5. Bot Permissionsでは次の最小権限を選択
   - View Channel
   - Send Messages
   - Read Message History
6. 生成されたURLからBotを自分のサーバーへ招待

Tokenはパスワードと同じ扱いにしてください。GitHub、チャット、画面共有などへ貼り付けないでください。

### 3. Ollamaを準備

[Ollama](https://ollama.com/) をインストールし、PowerShellで推奨モデルを取得します。

~~~powershell
ollama pull qwen3.5:4b
~~~

モデルは固定ではありません。.env の OLLAMA_MODEL を変更すれば、Ollamaにインストールした別モデルも利用できます。

~~~text
OLLAMA_MODEL=qwen3.5:4b
~~~

既定の接続先は http://localhost:11434 です。通常のLLM呼び出しでは OLLAMA_KEEP_ALIVE=1m が使われます。Ollamaのポートをインターネットへ直接公開しないでください。

### 4. Python環境を作成

~~~powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
~~~

PowerShellの実行ポリシーで有効化できない場合は、仮想環境を有効化せず、.venv\Scripts\python.exe と .venv\Scripts\pip.exe を直接使えます。

### 5. 設定ファイルを作成

.env.example を .env にコピーします。

~~~powershell
Copy-Item .env.example .env
~~~

.env を開き、少なくとも DISCORD_TOKEN を設定します。

~~~env
DISCORD_TOKEN=ここにDiscord Bot Token
BOT_NAME=むに
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen3.5:4b
OLLAMA_KEEP_ALIVE=1m
OLLAMA_TIMEOUT_SECONDS=120
DATABASE_PATH=data/bot.sqlite3
GAME_PROCESS_CONFIG_PATH=config/games.json
~~~

BOT_NAME は呼びかけに使う名前なので、利用者が自由に変更できます。空白や改行は入れないでください。

### 6. ゲーム設定を作成（必須）

Bot起動時に設定ファイルを読み込むため、ゲーム優先モードを使わない場合も作成します。まずサンプルをコピーします。

~~~powershell
Copy-Item config\games.example.json config\games.json
~~~

config/games.json の game_processes 配列へ、監視したいWindowsプロセス名を追加します。パスではなく実行ファイル名を指定してください。

~~~json
{
  "game_processes": [
    "VALORANT-Win64-Shipping.exe"
  ]
}
~~~

config/games.json はGit管理対象外です。ゲームモードを使わない場合でも、設定ファイルは空配列にできます。

~~~json
{
  "game_processes": []
}
~~~

### 7. 起動

Ollamaを起動した状態で、プロジェクトフォルダから実行します。

~~~powershell
python bot.py
~~~

Discord上でBotがオンラインになれば起動完了です。終了するには Ctrl+C を押します。

## 使い方

### 通常会話

Bot名を本文に含めるか、Botをメンションします。

~~~text
@むに 今日ヴァロやる？
むに これどう思う？
~~~

Bot名だけ、またはメンションだけを送った場合は、同じチャンネルの次の人間メッセージへ120秒以内に一度だけ返答します。

### 明示記憶

記憶の保存・削除はLLMを呼ばず、SQLiteへ直接行います。記憶は保存したサーバー・チャンネル内だけで使われます。

~~~text
@むに 覚えて 田中はジェット専
@むに 忘れて 田中はジェット専
~~~

同じ操作は /覚えて と /忘れて でも実行できます。一般ユーザーが削除できるのは、自分がそのチャンネルで保存した記憶です。

### Discordコマンド

起動時にスラッシュコマンドが登録されます。従来の ! プレフィックスも利用できます。

| コマンド | 用途 | 権限 |
| --- | --- | --- |
| /乱入 on / /乱入 off | 現在のチャンネルの自発乱入を切り替え | Administrator または Manage Channels |
| /乱入 status | 現在のチャンネルの設定を確認 | なし |
| /乱入 list | サーバー内の有効チャンネルを確認 | なし |
| !乱入 on / !乱入 off / !乱入 status / !乱入 list | 上記のプレフィックス版 | 同上 |
| /botwords / !botwords | 現在のチャンネルで覚えた語彙を表示 | Administrator または Manage Server |
| /memory / /memory query:検索語 | 記憶を検索 | Administrator または Manage Server |
| !memory [検索語] | 記憶を検索するプレフィックス版 | Administrator または Manage Server |
| /forget target:IDまたは本文 / !forget IDまたは本文 | 記憶を管理者削除 | Administrator または Manage Server |
| /status / !status | 現在の動作モードとLLM設定を表示 | Administrator または Manage Server |
| /覚えて content:本文 | 明示記憶を保存 | なし |
| /忘れて content:本文 | 自分が保存した記憶を削除 | なし |

管理コマンドの結果は、スラッシュコマンドでは実行者だけに表示されます。

## GAME MODE

Botは10秒ごとに config/games.json のプロセス名を確認します。

対象ゲームが起動すると、次の状態になります。

- 通常のLLM返答を停止
- 自発乱入を停止
- keep_alive=0 をOllamaへ送り、Bot用モデルをアンロード
- 語彙学習、明示記憶、管理コマンドは継続
- Botへの呼びかけにはLLMを使わず、短い固定返答を返す

ゲームがすべて終了するとNORMAL MODEへ戻ります。モデルを事前ロードすることはなく、次の会話で必要になったときだけ OLLAMA_KEEP_ALIVE の設定でロードします。Ollamaサービス自体は停止しません。

## データ保存とプライバシー

- 初期DBは data/bot.sqlite3 です。DATABASE_PATH で変更できます。
- data/ は起動時に自動作成され、DBはGitHubへアップロードされません。
- 語彙学習では、サーバー・チャンネルごとの単語頻度と、発言者ごとの単語頻度を保存します。会話本文は語彙学習のためには保存しません。
- 明示記憶では、ユーザーが覚えさせた本文を保存します。
- Bot設定（自発乱入のチャンネルなど）もSQLiteへ保存され、再起動後に維持されます。
- 通常会話では、現在のメッセージと限定した直近会話を、設定したOllama URLへ送ります。
- 既定のOllama URLは自分のPC上の localhost です。既定構成ではLLM推論はユーザー自身のPC上で行われます。
- Discordとの通信はDiscord APIを経由します。Ollama URLを外部ホストへ変更した場合、そのホストへ会話内容が送信されます。
- このBotは外部LLM API、Web検索、画像・音声処理、PC操作を行いません。

共有PCや複数人のサーバーで使う場合は、他人に見られて困る内容を記憶させないでください。Token、DB、.env は公開しないでください。

## 開発者向け

テストを実行します。

~~~powershell
python -m unittest discover -s tests -v
~~~

主な起動ファイルは bot.py です。設定の読み込みは config.py、Discord処理は bot/discord_client.py、人格プロンプトは prompts/system.txt にあります。

## 現在の対象外

- 会話全文の永久保存、会話要約、Fine-tuning、LoRA
- 自動推論、性格分析、人間関係分析、感情分析
- Embedding、Vector DB、外部Web検索
- 画像認識、音声、PC操作
- GPU使用率やVRAM容量による自動判定（現在はプロセス名判定）

## License

[MIT License](LICENSE)
