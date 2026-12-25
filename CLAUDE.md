# CLAUDE.md

このファイルは、Claude（Claude Code など）がこのリポジトリで作業するときの決まりごとです。

## このリポジトリについて

ボードのデバッガ（MCU-Link などの CMSIS-DAP のプローブ）を、AI エージェントから使うための MCP サーバーです。
まず、NXP の FRDM-MCXN947 を使うプロジェクトで使います。中では pyOCD を使っています。

## 役割の分担

- **Claude**：issue に沿って、コード・テスト・ドキュメントを書き、PR を出します
- **人（晴貴さん）**：PR をレビューし、マージします。実機での確認（docs/hardware_check.md）は、ボードのある手元で行います

Claude はマージしません。`main` へ直接 push もしません（空のリポジトリへの最初のコミットだけは例外でした）。

## 構成

```text
src/mcu_link_mcp/
├── settings.py     起動するときに決める設定
├── errors.py       想定内の失敗を表す例外（McuLinkError）
├── values.py       バイトの並びを、C の型に沿って読み解く
├── firmware.py     ELF を読む（名前・番地・行番号・型・呼び出し元のたどり方）
├── unwind.py       止まった場所から、呼び出し元をたどる（割り込みとフォールトもまたぐ）
├── faults.py       フォールトのレジスタを、言葉で説明する
├── peripherals.py  周辺レジスタを名前で探して読む（読むと変わるレジスタを見分ける）
├── debugger.py     pyOCD でチップを操作する。pyOCD の決まりごとの埋め合わせも、ここに集める
├── serial_log.py   シリアルポート（VCOM）のログを、裏で集める
└── server.py       上の機能を MCP のツールとして公開する薄い殻と、コマンドの入口
tests/
├── sim/            シミュレートしたチップとプローブ（本物の pyOCD をつなぐ相手）
└── fixtures/       テスト用のファームウェア（原稿と ELF）と CMSIS-Pack
scripts/make_fixtures.py   fixtures の ELF と CMSIS-Pack を作り直すスクリプト
docs/hardware_check.md     実機で確かめること
```

values・firmware・unwind・faults・peripherals は、pyOCD にも MCP にも依存させません。ボードがなくても、
それだけでテストできるようにするためです。

## 決まりごと

### コメント

- **初めて読む人にも分かるように、です・ます調で、優しく丁寧に書きます**
- 「何をしているか」だけでなく、「なぜそうするのか」を書きます
- 専門用語（ELF、DWARF、ウォッチポイントなど）は、初めて出てくるところで説明します
- docstring は Google スタイル（`Args:` / `Returns:` / `Raises:`）で、日本語で書きます

### ツールの作り

- チップを書き換えるツールは、`--allow-write` を付けたときだけ登録します。ふだんは、AI が間違えても
  ファームウェアが消えないようにするためです
- 影響の大きさを、注釈（`READ_ONLY`・`CONTROL`・`DESTRUCTIVE`）で伝えます
- 想定内の失敗は、理由と直し方が分かる文にして `McuLinkError` で投げます（`server.py` の `_as_tool_error` が
  `ToolError` に変えます）
- サーバーが終わるときは、どんな終わり方でも、コアを動かしてからプローブを手放します
- **標準出力に print() しません。** stdio では標準出力が MCP のやり取り専用だからです。
  ログは標準エラー出力に出します。pyOCD が標準出力に書くもの（進み具合など）も止めます

### pyOCD の扱い

- pyOCD の決まりごと（debugger.py の先頭の一覧）は、中の仕組みに頼って埋め合わせています。版を上げるときは、
  テストを通したうえで、実機での確認もやり直します
- ホームのフォルダにファイルを書かせません（知らないターゲットの名前を渡すと、pack の一覧を書きます）
- ロックされたチップを、勝手に消去して開けません（`auto_unlock` は False のままにします）
- MCX N の IFR（CFPA・CMPA）には書き込みません

### テスト

- 変更には必ずテストを付けます。`uv run pytest` と `uv run ruff check` が通ってから push します
- 偽物にするのはチップだけにして、pyOCD は本物を使います。pyOCD の関数を差し替えるテストでは、
  呼び方の間違いに気づけないためです
- ELF を使うテストは、GCC と clang の 2 つで繰り返されます。どちらでも通るようにします
- fixtures の ELF と CMSIS-Pack は手で編集しません。`tests/fixtures/` の原稿を直し、`scripts/make_fixtures.py` で作り直します
- 実機でしか分からない問題を直したら、シミュレートしたチップでも同じことが起きるようにして、テストを足します

## Git / GitHub

- issue → ブランチ `feature/<issue 番号>-<内容>` → PR → 人が Squash and merge、の流れで進めます
- issue のタイトルは `[v1-N] 内容` の形にします（v1 の N 番目の作業）
- PR のタイトルは `[#<issue 番号>] 内容`、本文は `.github/pull_request_template.md` に従います
- コミットメッセージは日本語で、1 行目の末尾に `(#<issue 番号>)` を付けます
- GitHub の操作は REST API（`gh api`）で行います（クラウドの環境では GraphQL が使えないため）
- このリポジトリは公開しています。使っているプロジェクトの中身（要件、設計、コード）は書きません
