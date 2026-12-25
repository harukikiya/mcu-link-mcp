# mcu-link-mcp

ボードのデバッガ（MCU-Link）を、AI エージェント（Claude Code など）から使えるようにする MCP サーバーです。
「止まったから調べて」と頼むと、AI がコアを止め、変数や呼び出し元を読み、原因の行を答えられるようになります。

NXP の FRDM-MCXN947 に載っている MCU-Link で使うために作りました。中では
[pyOCD](https://pyocd.io/) を使っているので、CMSIS-DAP のプローブと、pyOCD が扱えるチップなら、ほかのボードでも使えるはずです。

> NXP とは関係のない、非公式のツールです。

> [!IMPORTANT]
> **実機（FRDM-MCXN947）では、まだ確かめていません。** いまのテストは、シミュレートしたチップに本物の pyOCD をつないで
> 動かしています。実機で確かめることは [docs/hardware_check.md](docs/hardware_check.md) にまとめました。

## 頼み方の例

| こう頼むと | AI が使うツール |
| --- | --- |
| 「動いたまま `s_status` の値を見て」 | `read_variable` |
| 「`HardFault_Handler` で止まってる。原因は？」 | `halt` → `diagnose_fault` |
| 「この変数を書き換えているのは誰？」 | `set_watchpoint` → `wait_for_halt` → `backtrace` |
| 「CAN のエラーカウンタを見て」 | `read_peripheral` |
| 「書き込んで、起動のログを確かめて」 | `flash` → `read_log` |

`diagnose_fault` の結果の例です（テスト用のファームウェアで、わざと存在しない番地を読ませたもの。一部を省いています）。

```json
{
  "summary": "HardFault が起きました。原因の場所は demo_read_word（demo.c:120）です。",
  "address": "0xccccccc0",
  "origin": {
    "function": "demo_read_word",
    "source": "demo.c:120",
    "instruction": "ldr r3, [r3]",
    "locals": {"address": "0xccccccc0"}
  }
}
```

## Claude Code に登録する

プロジェクトのルートに `.mcp.json` を置きます。[uv](https://docs.astral.sh/uv/) の `uvx` が、このリポジトリから
直接インストールして起動します。

```json
{
  "mcpServers": {
    "mcu-link": {
      "type": "stdio",
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/harukikiya/mcu-link-mcp@<コミット>",
        "mcu-link-mcp",
        "--target", "mcxn947vdf",
        "--pack", "path/to/NXP.MCXN947_DFP.26.09.00.pack",
        "--elf", "build/firmware.elf"
      ]
    }
  }
}
```

- パスは、サーバーを起動したフォルダ（ふつうはプロジェクトのルート）からの相対パスで書けます
- 最初はライブラリを入れるのに時間がかかり、Claude Code の起動の待ち時間に間に合わないことがあります。先に一度
  `uvx --from git+https://github.com/harukikiya/mcu-link-mcp@<コミット> mcu-link-mcp --help` を動かしておくと確実です
- フラッシュへの書き込みも AI に任せるなら、`args` の最後に `"--allow-write"` を足します

### 引数

| 引数 | 意味 | 既定 |
| --- | --- | --- |
| `--elf` | ビルドしたファームウェアの ELF。関数や変数の名前、行番号を使うのに要ります | なし（番地だけで動きます） |
| `--pack` | チップの CMSIS-Pack（`.pack`）。MCX N のように、pyOCD に最初から入っていないチップで要ります。周辺レジスタの名前も、ここから読みます | なし |
| `--target` | pyOCD のターゲットの名前 | プローブが名乗る名前から探します |
| `--allow-write` | チップを書き換えるツール（`flash`、`write_memory`）を使えるようにします | 使えません |
| `--serial-port` | ログを読むシリアルポート。USB の ID か、ポートの名前（`/dev/cu.usbmodem…`、`COM3`） | `1FC9:0143`（MCU-Link） |
| `--baud-rate` | シリアルポートの速さ | `115200` |
| `--probe` | 使うプローブの ID（の一部）。プローブが複数あるときに指定します | 1 つだけなら要りません |
| `--frequency` | SWD の速さ（Hz） | pyOCD の既定（1 MHz） |
| `--verbose` | pyOCD の詳しいログを、標準エラー出力に出します | 出しません |

## ツール

**読むだけ**（プログラムの動きを変えません）

| ツール | できること |
| --- | --- |
| `status` | つなぎ方、コアの様子、ブレークポイント、ELF、ログの状態。最初にこれを呼びます |
| `read_variable` | グローバル変数と static 変数を、C の型に沿って読みます（構造体はメンバーごと、列挙型は名前で） |
| `read_memory` | メモリを 16 進数で読みます |
| `list_peripherals` / `read_peripheral` | 周辺レジスタを、ビットの意味に分けて読みます |
| `read_log` | ファームウェアが UART に出したログ（MCU-Link の VCOM）を読みます。特定の行が出るまで待てます |
| `find_symbol` | ELF の中の関数と変数を探します（ボードがなくても使えます） |
| `list_probes` | つながっているプローブの一覧です |

**コアを止めて調べる**

| ツール | できること |
| --- | --- |
| `halt` / `resume` / `wait_for_halt` | 止める、動かす、止まるのを待つ |
| `step` | 1 行か 1 命令ずつ進めます |
| `set_breakpoint` / `set_watchpoint` / `remove_breakpoint` | 関数や行で止める、変数が書き換わったら止める、消す |
| `backtrace` / `read_registers` | 呼び出し元とローカル変数、CPU のレジスタを読みます |
| `diagnose_fault` | HardFault などの種類と、原因の行を調べます |
| `reset` | リセットします（最初で止めることもできます） |
| `connect` / `disconnect` | プローブを開く、手放す |

**書き換える**（`--allow-write` を付けたときだけ使えます）

| ツール | できること |
| --- | --- |
| `flash` | ELF を書き込み、読み直して確かめてから、動かします |
| `write_memory` | RAM を書き換えます（前の値も返します） |

## 使うときの注意

- **プローブとシリアルポートは、1 つのプログラムしか使えません。** AI が使っている間は、`pyocd` やシリアルのターミナルが
  「使用中」で失敗します。AI に「デバッガを手放して」と頼むと、`disconnect` を呼びます
- **コアを止めている間は、通信や周期の処理も止まります。** モータなど、止まると困るものをつないでいるときは気をつけてください。
  サーバーが終わるときは、止まっていたコアを動かしてから手放します
- **読むだけで中身が変わるレジスタは、ふだんは読みません**（CAN の ESR1 のエラーの印など）。SVD に書かれていないものは
  見分けられません
- **起動とデバッグの設定の領域（MCX N の IFR、CFPA・CMPA）には書き込みません。** 書き間違えると、チップを元に戻せなくなるためです
- ELF とフラッシュの中身が違うと、変数も行番号もずれます。つないだときに比べて、違えば結果に警告（`warning`）を付けます

### できないこと

- 最適化したビルド（`-O2` など）では、レジスタに置かれたローカル変数は読めません
- RTOS のタスクの一覧や、2 つ目のコアは扱いません
- TrustZone の Secure と Non-secure をまたぐ割り込みは、呼び出し元をたどれません

## 開発

```bash
uv sync --group dev
uv run pytest                          # テスト（ボードは要りません）
uv run ruff check                      # lint
uv run python -m tests.sim             # シミュレートしたチップにつないだサーバーを起動します
```

テストでは、CPU エミュレータ（Unicorn）で動くチップを [tests/sim/](tests/sim/) に作り、本物の pyOCD をつないでいます。
テスト用のファームウェアは、GCC と clang の両方でビルドしたものを使います。デバッグ情報の書き方が、コンパイラによって違うためです。

決まりごとは [CLAUDE.md](CLAUDE.md) にあります。

## ライセンス

[BSD 3-Clause License](LICENSE)
