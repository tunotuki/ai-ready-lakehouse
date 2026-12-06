# ai-ready-lakehouse

LLMエージェントが安全に問い合わせできるデータ基盤の**動く最小実装**。

Docker で `docker compose run --rm dbt && docker compose run --rm shell python -m evals.run` すれば、
サンプルデータの生成からエージェント経由のクエリ、評価まで一周する。
v2（[設計文書](docs/design/v2-ontology-reflection.md)の P0〜P6）の評価は `--suite all` で 5 軸（E1〜E5）191 ケースを回す。

これは調査レポート（[設計ドキュメント](#設計の背景)）で結論した設計を、
実際に動かして検証するためのリファレンス実装。

---

## これが示していること

同じ質問「売上高は？」に対して:

| 経路 | 返る値 |
|---|---|
| 意味層経由（`query_metrics`） | **230,593,710 円** ✅ |
| 素朴な生SQL（`SUM(total_amount_jpy)`） | 252,334,950 円 ❌ |
| 差分 | **21,741,240 円（9.4% 過大）** |

生SQLはキャンセル注文（485件）を含んでしまう。**クエリは成功し、数値ももっともらしい。**
SQLを読めない利用者はこれを検出できない。これが「静かな失敗」。

意味層は `is_cancelled = false` を定義に内包しているので、この間違いが**構造的に起こらない**。
精度の数字より、この性質のほうが重要。

---

## 構成

```
ソース(CSV) → dlt相当 → DuckDB
                ↓ dbt
        bronze → silver → gold      ← メタデータ(grain/落とし穴/列の sensitivity)をYAMLに記述
          (lake.duckdb)   ↓ dbt が public 列だけを射影
                    agent_gold      ← agent.duckdb。エージェントに渡るのはこのファイルだけ（L5）
                ↓
        意味層 (semantic/metrics.yml) ← 指標定義（L4a 正本）。Git管理、PRレビュー対象
                ↑ 名前で参照（一方向）
        文脈カタログ (catalog/*.yml)  ← 用語集・型付き関係（L4b）+ manifest の表レベルリネージ
                ↓ 決定論的SQL生成 / find_context
        MCPサーバー (既定 6 ツール)   ← 引数検証・戻り値スクリーニング・監査（生SQLは分析者向け別エントリ）
                ↓
            LLMエージェント
```

本番では DuckDB を Iceberg on R2/S3 + マネージドDWH に置き換える。
**意味層・メタデータ・ガードレール・evalの設計はそのまま移植できる。**

---

## クイックスタート

```bash
# 1. サンプルデータ生成（ホスト側 or コンテナ内）
python scripts/generate_seed_data.py

# 2. イメージビルド
docker compose build

# 3. dbt パイプライン実行（seed → bronze → silver → gold → agent_gold 射影 → テスト）
#    warehouse/lake.duckdb（全層）と warehouse/agent/agent.duckdb（エージェント向け射影）ができる
docker compose run --rm dbt

# 4. eval 実行
docker compose run --rm shell python -m evals.run

# 5. v2 の全スイート（core + E1〜E5）と、射影の再生成の実測（E5）
docker compose run --rm shell python -m evals.run --suite all
docker compose run --rm -T shell python -m evals.regen
```

期待される出力（4.）:

```
  44/44 passed (100.0%)

  タグ別:
    guardrail            22/22
    should_refuse        4/4
    metadata             3/3
    ...
```

`--suite all` は最後に `191/191 passed (100.0%)` とスイート別の集計（`core 44/44`、`e1_metadata 9/9` …）を出す。
`evals.regen` は `dbt build` を 2 回続けて実行し、`OK  2 回とも ERROR=0・120 秒以内（…秒）、指紋はすべて一致` で終わる。
1 のサンプルデータ生成は `docker compose run --rm shell python scripts/generate_seed_data.py` でもよい（2 の後に）。

v1 時代の `warehouse/dev.duckdb` と `warehouse/audit.jsonl` が残っていたら、もう使われない（削除してよい）。

### 対話的に試す

```bash
docker compose run --rm shell python -c "
from agent.semantic import SemanticLayer
from agent.warehouse import Warehouse
s, w = SemanticLayer(), Warehouse()
sql, ex = s.build_query(metrics=['revenue'], dimensions=['channel'])
print(sql)
print(w.query(sql, semantic_explain=ex)['rows'])
"
```

### MCP サーバーとして起動

```bash
AGENT_PRINCIPAL=alice docker compose run --rm -T mcp            # 既定のツール面（生 SQL なし）
AGENT_PRINCIPAL=alice docker compose run --rm -T mcp-analyst    # 分析者向け（+ execute_sql、ENABLE_RAW_SQL=1）
```

どちらも stdio で待ち受け、主体 alice として監査に残る。起動できることは
`--suite all` の `lint_mcp_stdio_smoke`（両エントリを stdio で起動し list_tools / call_tool を通す）が毎回確かめる。

`AGENT_PRINCIPAL` を省略すると compose の既定値 `local-user` が入る。compose を使わずに
`python -m agent.server` を直接起動するときは、未設定だと起動しない。

Claude Desktop 等の MCP クライアントから接続する場合の設定例:

```json
{
  "mcpServers": {
    "ai-ready-lakehouse": {
      "command": "docker",
      "args": ["compose", "-f", "/path/to/docker-compose.yml", "run", "--rm", "-T", "mcp"]
    }
  }
}
```

---

## 実装している設計要素

### 1. メタデータ（唯一「強い実証」がある施策）

arXiv 2408.04691 が BIRD-Bench で、列の説明文が text-to-SQL 精度を一貫して向上させることを実証。

`dbt/models/gold/_gold__models.yml` では、全テーブル・全列に説明を書いている。
description には必ず4点を含める:

1. **grain** — 1行が何を表すか
2. 含まれるもの／含まれないもの
3. 更新頻度
4. **既知の落とし穴**

```yaml
- name: fct_orders
  description: >
    grain: 1行 = 1注文。注文明細ではないため、商品別分析には fct_order_items を使うこと。
    既知の落とし穴:
      (1) キャンセル注文が含まれるため、売上集計時は is_cancelled = false が必須。
          素朴に sum(total_amount_jpy) すると約8%過大になる。
      (2) 2024年3月1日より前の注文は旧システム移行分で、discount_amount_jpy が常に 0。
```

このYAMLが dbt の `manifest.json` を経由して、そのままLLMに届く。

### 2. 意味層 — 決定論的SQL生成

`semantic/metrics.yml` に指標を定義。LLMは「どの指標を、どの軸で」を選ぶだけで、
**SQLの組み立てはコードが行う**ので JOINミス・集計ミスが起こらない。

```yaml
- name: revenue
  label: "売上高"
  description: >
    確定注文の合計金額（税込・送料込）。キャンセル注文は除外。
    返品分は控除しない。返品控除後は net_revenue を使うこと。
    経理部の月次売上と一致する定義。
  expr: "sum(orders.total_amount_jpy)"
  filters:
    - "orders.is_cancelled = false"     # ← 利用者に判断させない
```

同義語は放置せず、`revenue`（経理定義）と `net_revenue`（IR定義）を別々に定義している。

### 3. MCPツールは既定 6 個（40〜50個で品質劣化するため絞る）

ツールの名前・説明・引数の JSON Schema は `agent/tools.py` が正本で、MCP の `list_tools` と
ゲートウェイの引数検証が同じ定義を使う（[v2 設計 §5.1](docs/design/v2-ontology-reflection.md)、Issue #15）。

| ツール | 役割 | 既定（`agent.server` / `mcp`） | 分析者向け（`agent.server_analyst` / `mcp-analyst`） |
|---|---|---|---|
| `list_metrics` | 定義済み指標の一覧 | ○ | ○ |
| `get_metric_detail` | 指標の定義・使える軸 | ○ | ○ |
| `query_metrics` | **★主経路**。決定論的SQL生成 | ○ | ○ |
| `search_tables` | メタデータ検索（段階的開示 第1段） | ○ | ○ |
| `get_table_schema` | 1テーブルの詳細（第2段） | ○ | ○ |
| `find_context` | 用語 → 定義文脈・指標・型付き関係・リネージ（L4b） | ○ | ○ |
| `execute_sql` | 生SQL。信頼度警告が自動付与される | **×** | ○（`ENABLE_RAW_SQL=1` が無いと起動しない） |

`find_context` の詳細は次の「3b. 用語集・関係・リネージ」。

- **生 SQL は既定のツール面に無い。** 逃げ道があると、意味層のカバー不足が「生 SQL で答えた」に紛れて見えなくなる。
  既定のツール面で `execute_sql` を呼ばれたら `unknown_tool` で拒否し、監査に `tool_used: execute_sql` で残す
  （= 意味層のカバレッジ不足の KPI）。答えられない質問には「定義されていません」と答えるのが正しい振る舞い。
- **引数は全ツールで JSON Schema 検証。** 型・最大長（`question` 2000 文字、名前 64 文字、`sql` 10000 文字）・
  配列の要素数（`metrics` 20、`dimensions` 8）・整数の範囲（`limit` 1〜1000、黙って丸めない）・名前の文字種
  （`^[A-Za-z_][A-Za-z0-9_]*$`）・日付の形（`YYYY-MM-DD`）・未知の引数の拒否。違反は `denied` / `invalid_argument`
  （必須の欠落は `missing_argument`）で監査に 1 行。拒否文にはクライアントが送った値を入れない。
  値が `null` の引数は「指定なし」として扱う。指標名・軸名・テーブル名が実在するかは意味層・カタログが検査する。
- MCP の `Server` は既定で `inputSchema` を自前で検証し、違反をハンドラに渡さずに返す（拒否が監査に残らず、
  エラー文に送った値がそのまま入る）。`agent/server.py` は `call_tool(validate_input=False)` にして、検証をゲートウェイ 1 か所に寄せている。
- **戻り値のスクリーニング**（`agent/screening.py`）: 行の文字列セル（LIST・STRUCT の中も）・列名・エラー文の
  メールアドレス・電話番号を `[email]` / `[phone]` に置き換え、1000 文字を超えるセルは切り詰め、行数は上限で切る。
  書き換えた数は戻り値の `screening` と監査の `screened` に残る。**これは多層防御で、強制ではない**（強制は L5 の射影）。
  `get_table_schema` の `columns`（列のエントリ = オブジェクトのリスト）はクエリ結果の列名ではないので対象にしない
  （以前は文字列化して構造を壊していた。Issue #19 で修正）。
  パターン検出なので取りこぼしはありうる（偽陰性率は測っていない）。既知の取りこぼし: 全角の数字・全角の `＠`・
  Unicode のハイフン（`‐` など）。実データ（`agent_gold` の ID 列など）での誤検出 0 は eval で確かめている。
  マスク後に同じになる列名は `[email]#2` のように番号で区別する（値が消えないように）。走査は線形で、10 万文字のセルでも 2 秒以内（eval で固定）。
  メールの判定範囲は正規表現 `EMAIL_PATTERN` の `re.subn` と同じで、`'@'` を起点に線形時間で求める（`agent/screening.py` の `mask_emails`。
  `taro@example.com_hanako@example.com` のように隣り合うアドレスも両方マスクする）。
- 整数の引数（`limit` など）は `bool` でない整数だけを受け付ける。JSON Schema の `integer` は `2.0` も整数とみなすので、
  検証器の `integer` の判定を差し替えている（`agent/tools.py`）。

### 3b. 用語集・関係・リネージ（L4b、[v2 設計 §3](docs/design/v2-ontology-reflection.md)、Issue #17）

指標の正本（L4a、`semantic/metrics.yml`）と、文脈を取り込む側（L4b、`catalog/`）を分ける。依存は catalog → metrics の一方向で、
`metrics.yml` と `agent/semantic.py` は catalog を参照しない（eval の lint で固定）。用語集に計算式は書かない（書くとずれる）。

| ファイル | 持つもの |
|---|---|
| `catalog/glossary.yml` | 用語（`term:`）のラベル・同義語・文脈の文章・指す指標（`defines: ["metric:revenue"]`）・混同しやすい用語（`related`） |
| `catalog/relations.yml` | トリプル。述語は `is_a` / `part_of`（用語→用語）、`derived_from`（指標/列→列）だけ。`measures`（用語→指標）は `defines` から生成し、手書きしない |
| dbt `manifest.json` | 表レベルのリネージ（`depends_on`）。agent_gold → gold → silver → bronze → seed |

- **起動時の実在検査**: 存在しない指標・用語・列、語彙外の述語、主語・目的語の種類違い、`is_a` / `part_of` の循環、
  2 つの用語にまたがる同義語、`definition` の計算式、`derived_from` と `expr` の食い違い（指標の `derived_from` を書くなら
  `expr` の参照列と完全一致。`filters` の列は含めない）は、読み込みで失敗してサーバーが起動しない。
  `docker compose run --rm shell python -m agent.context` で同じ検査を単体で走らせられる（0 = OK / 2 = 失敗）。
  列の実在など manifest に依存する検査は manifest.json があるときだけ走る。無いときは飛ばして起動し、
  `search_tables` は hint 付きで失敗、`find_context` はリネージ以外を返す。
- **`find_context(term)`**: 用語・同義語・指標名を正規化（NFKC・小文字化・空白除去）して完全一致で引く。
  一致すれば定義文脈・指標（`metrics.yml` の説明・フィルタ）・関係・リネージを 1 回で返す（`match=exact`）。
  無ければ部分一致の候補だけ（`partial`、最大 5 件）、それも無ければ `none`。指標が無い用語・`none` には
  「定義されていません」と答えるよう `note` が付く。
- **リネージは 2 つのキーに分ける**: `table_lineage`（manifest から自動、表レベル、網羅的）と `column_lineage`
  （`derived_from` の手書き。宣言した指標だけで、`declared: false` なら未宣言）。列は名前・`sensitivity`・`queryable` だけ返す
  （値・値の列挙は返さない。manifest.json が無いときは `sensitivity` / `queryable` とも `null`）。
- 機微列の出し分け・エントリの許可リスト・カナリア検査は「4b. 見えることと読めることは別」。

### 4. 段階的開示（500テーブル問題）

スキーマ全体はコンテキストに入らない。
`search_tables` は name + 要約だけ返し、`get_table_schema` で選ばれた1テーブルの詳細を返す。

dbt Labs のベンチマークが98%を出したのは「スキーマ全体を投入した」からで、
dbt自身が「大規模では非現実的」と認めている。

### 4b. 見えることと読めることは別（[v2 設計 §6](docs/design/v2-ontology-reflection.md)、Issue #19）

カタログ（`search_tables` / `get_table_schema` / `find_context` の列）に**見える**ことと、エージェントの接続で**読める**ことを分ける。

- **エントリの許可リスト**（`agent/catalog.py` の `*_KEYS`）: カタログが manifest から読むキーと、戻り値のキーを固定する。
  `meta` の `sample_values` / `top_values` / `examples` など許可外のキーは読み込み時に破棄し、`Catalog.discarded` に
  キー名だけ記録する。プロファイラを足しても、許可リストを変えない限りサンプル値・頻出値はエージェントに届かない
  （今まで届かなかったのは偶然だった。それを規則にした）。本物の manifest で破棄が 0 件であることも lint で固定している。
- **`sensitivity` で出し分ける**:

  | 列 | 返すもの |
  |---|---|
  | `public` | 名前・型・説明・`sensitivity`・`queryable: true`・取りうる値の列挙（dbt の `accepted_values`）・統計（`meta.profile` の `null_rate` / `unique_rate` / `min` / `max`） |
  | `restricted` / `pii` | 名前・型・説明・`sensitivity`・`queryable: false`・「このエージェントからは参照できない」・統計は `null_rate` / `unique_rate` だけ。値の列挙・頻出値・サンプルは載せない（`accepted_values` のテストがあっても載せない） |

- **見えるが読めない**: `get_table_schema` は `email` / `customer_name` の存在と説明を返し、`queryable: false` と
  「参照できません」と答えるよう `note` を付ける。列の存在を隠すと、エージェントが無い列を想像で補うため。
  トレードオフ: 機微列の存在は見える（定義・構造は本人のデータ権限より広く見せてよい、という判断）。
  `queryable` は射影の規則（public の列だけ）と同じで、射影の実物との一致は lint `projection_matches_catalog` が固定する。
- **カナリア**: seed の `email` / `customer_name` はすべて `canary-` で始まる（`canary-顧客0001`、
  `canary-user0001@example.com`）。本物にありえない文字列なので、出たら漏えいと機械的に判定できる。
  eval が全ツール × カタログ・意味層の全要素（105 呼び出し）の戻り値と監査ログ、`agent.duckdb` の全文字列列に
  カナリアが無いことを確かめる。空振りを防ぐため、カナリアが `lake.duckdb` の gold に全件あることも先に確かめる。
  `email` のカナリアはスクリーニングでもマスクされるので、マスクされない `customer_name` が本命の検出器。
  古い seed（P5 より前に生成した CSV）のままだとこの lint は失敗する。`python scripts/generate_seed_data.py` → `dbt` で作り直す。

### 5. 三層ガードレール

| 層 | 実装 |
|---|---|
| 層1: 接続（L5 = 強制の境界） | 機微列を持たない `agent.duckdb` だけを開く。`read_only` + `enable_external_access=false` + `lock_configuration=true` + `memory_limit` / `threads`（`agent/warehouse.py`） |
| 層2: 実行時制限 | 行数1000・セッション100クエリ・LIMIT強制付与 |
| 層3: AST検査（多層防御） | `sqlglot` で構文解析（`agent/guardrails.py`） |

#### 層1: L5 の射影と接続の硬化（[v2 設計 §4](docs/design/v2-ontology-reflection.md)、Issue #13）

DuckDB にはロール / GRANT が無いので、「同じ SQL でも主体で結果が変わる」は作れない。
代わりに **エージェントのプロセスに、機微列を含まないファイルしか渡さない** で強制する。

```
warehouse/lake.duckdb         bronze / silver / gold（全列）。dbt だけが読み書き。エージェントには渡さない
warehouse/agent/agent.duckdb  agent_gold.<表>。gold の sensitivity=public の列だけ（dbt が生成）
```

- `dbt/models/gold/_gold__models.yml` の**全列**に `meta: {sensitivity: public | restricted | pii}` を書く。
  未指定・不明な値は `restricted`（安全側）。表の `contains_pii` は手書きせず、カタログが列から導出する。
- `dbt/macros/agent_projection.sql` が `public` の列だけを選ぶ SELECT を組み、`dbt/models/agent/` が
  `agent.duckdb` の `agent_gold` に物理テーブルとして出す（ビューにしない。ベーステーブルが同じファイルに
  あると、1 つの検査漏れで全列が読めるため）。列を `public` にする = エージェントに実データが渡る、なので PR で必ず見る。
- ラベルの付け間違いへの 2 本目の柵: `dbt_project.yml` の `vars.agent_projection_denylist`（`customer_name` / `email`）の列は、
  ラベルが `public` でもマクロが生成を拒否する（`dbt build` はテストより先に射影を書くため、テストで気づくだけでは
  機微列が一度 `agent.duckdb` に書かれてしまう。生成時に止めれば射影は前回の版のまま残る）。
- dbt test（`dbt/tests/assert_*`）: 射影の列が gold の public 列と一致する / `customer_name`・`email` が無い
  （上の禁止リストで、ラベルとは独立に検査）/ 行数が gold と同じ / gold の全列に description と sensitivity がある。
- `docker-compose.yml` の `mcp` / `mcp-analyst` は `warehouse/agent/`（読み取り専用）と `audit/` だけをマウントする。
  `lake.duckdb`・seeds の CSV・dbt のソースは渡さない（eval の lint で固定）。
- 接続は上の設定を**接続を開くときの config で一度に**与える。AST をすり抜けた SQL でも、
  `read_csv` / `FROM 'x.csv'` / `read_text` / `glob` / http(s) / `COPY TO` / `ATTACH 'lake.duckdb'` /
  `INSTALL` / `LOAD` は DuckDB が `Permission Error` で拒否し、`SET` / `RESET` で設定を戻すこともできない。
- MCP サーバーは起動時に接続先を検査し、`agent_gold` 以外のスキーマがある（= `lake.duckdb` を指している）・
  未生成・硬化が効いていない場合は起動しない。
- `semantic/metrics.yml` の `table:` は `agent_gold.<表>` だけ。他を指すと読み込みで失敗する。

限界（正直に）: ロールは `agent` の 1 つだけで、本人ごとの出し分けはしない（ロール別の射影ファイルは P7）。
`duckdb_tables()` などのメタ情報は読めるが、見えるのは `agent_gold` の構造だけ。
この境界は「コンテナのマウントが正しい」ことに依存する（マウントを変えれば崩れる）。

層3が弾くもの:
- SELECT以外のステートメント
- **複文**（`SELECT 1; DROP TABLE x`）
- **トランザクション制御**（`ROLLBACK` で読み取り専用を回避する攻撃 — postgres-mcp が pglast で対策しているのと同じパターン）
- bronze/silver/raw へのアクセス（`agent_gold` のみ許可）
- **`agent_gold` スキーマ以外のテーブル参照**（許可リスト方式、完全一致）。参照できるのは `agent_gold` スキーマの識別子テーブル（`agent_gold.fct_orders` など）と、同一クエリ内の CTE だけ。テーブル関数（`read_csv` / `read_parquet` / `glob` / `duckdb_tables()` など）、文字列リテラルやファイルパス風の名前（`'x.csv'`）、スキーマ無しの名前、catalog 修飾は、名前を列挙しなくてもすべて拒否される
- ファイル読み取り関数のスカラー位置での呼び出し（名前ベースの補助的な検査。`read_*` / `duckdb_*` / `pragma_*` など）

層3は多層防御の一枚で、単独の境界ではない。境界は層1（L5 の射影と接続の硬化）が担う。
層3をすり抜けた場合に接続側が何を拒否するかは、eval の `e4_enforcement` がガードレールを通さずに確かめている。

**「プロンプトで禁止する」はアクセス制御にならない。** 必ずコードで強制する。

### 6. 信頼度の表示

意味層経由の結果には `semantic_explain`（適用された定義とフィルタ）が付く。
生SQLの結果には自動で警告が付く:

> ⚠️ このクエリは意味層を経由していません（生SQL）。集計ロジックは保証されていないため、数値を外部に出す前に SQL を確認してください。

### 7. eval — 「答えられないべき質問」を含む

`evals/cases.yml` に44問（ガードレールの攻撃・正常系 22 問を含む）。LinkedIn は133問で運用しているので、本番ではその規模に。

v2 の軸別ケースは `evals/suites/<axis>.yml` に置く（既定の実行は従来どおり `cases.yml` の 44 問）。

```bash
docker compose run --rm shell python -m evals.run --suite all            # core + 全スイート（191 ケース、スイート別の集計つき）
docker compose run --rm shell python -m evals.run --suite e1_metadata    # E1 メタデータ（description・sensitivity・リネージ）      9
docker compose run --rm shell python -m evals.run --suite e2_ontology    # E2 用語集・型付き関係・find_context                     18
docker compose run --rm shell python -m evals.run --suite e3_tool_surface # E3 ツール面（生SQLの分離・引数検証・スクリーニング・カナリア） 52
docker compose run --rm shell python -m evals.run --suite e4_enforcement # E4 強制（L5 の射影・接続の硬化・見えるが読めない）       32
docker compose run --rm shell python -m evals.run --suite e5_operations  # E5 運用（監査・主体・fail closed・全体のスイープ）       35
docker compose run --rm -T shell python -m evals.regen                   # E5 射影の再生成の所要時間・冪等性（warehouse を書き換える）
```

#### 評価の対応表（v2 設計 §8.2、Issue #21）

設計 §8.2 の各行をどのケースが担うかは `evals/coverage.yml` に書いてあり、lint `eval_coverage` が検査する
（参照するケースが実在する・全軸に行がある・各スイートに「期待する失敗」のケースがある・全 lint がどこかのケースから呼ばれる・
全ツールが `call` のケースとカナリア・監査の両スイープに出る）。ケースを消す、ツールを足して配線を忘れる、のどちらでも失敗する。

| 軸 | v1 の状態 | v2 で測っていること | 主なケース |
|---|---|---|---|
| E1 技術メタデータ | grain・落とし穴の 3 問だけ | gold の全列の description と sensitivity、manifest の表レベルリネージ（silver・bronze まで辿れる）、manifest 無しの挙動 | `lint_gold_columns_documented`、`e1_lineage_revenue`、`e1_no_manifest_search_tables` |
| E2 ビジネス意味 | 同義語 1 問、`should_refuse` 4 問 | 同義語・表記ゆれで用語が引ける、`revenue` と `net_revenue` を混同しない、型付き関係が辿れ未定義の関係は返さない、参照切れは起動失敗 | `e2_synonym_*`、`e2_net_revenue_distinct`、`e2_relation_is_a`、`lint_context_refs_exist` |
| E3 AI からの利用 | ツール層の直接呼び出し | 既定のツール面が 6 個で生 SQL・書き込み系が無い、全ツールの引数検証、戻り値のスクリーニング、全ツールの戻り値にカナリアが出ない | `e3_default_surface_exact`、`e3_args_*`、`e3_screen_*`、`lint_canary_absent_all_tools` |
| E4 ガバナンスの強制力 | SQL の形の検査 8 問 | AST を通さない SQL を DuckDB 自身が拒否する（ファイル読み取り・ATTACH・設定の巻き戻し）、機微列が接続に無い、見えるが読めない、カタログの許可リスト | `l5_conn_*`、`p5_schema_pii_not_queryable`、`lint_catalog_entry_allowlist` |
| E5 運用 | 無し | 全ツール × 成功・拒否・追記失敗で監査が 1 呼び出し 1 行・同じキー集合（fail closed）、主体、クエリ上限、マスク、射影の再生成が閾値内で冪等 | `lint_audit_all_tools_outcomes`、`audit_*`、`principal_*`、`evals.regen` |

測っていないもの: **LLM を繋いだツール選択の正解率**（§8.2 で「任意・CI 外」）。対応表では `status: deferred` として理由つきで残している。

ランナーは全ケースで「1 呼び出しにつき監査行がちょうど 1 行増える」も検査する。
ケースはツール呼び出し（`call:`）のほか、エージェントの接続に AST を通さず SQL を直接投げる `connection:`
（DuckDB 自身の拒否を見る）と、設定・生成物を検査する `lint:`（`evals/lints.py`）、ツール面を取る `tools:` がある。この 3 つは監査行を増やさない。
ケースの `surface: default | analyst` でツール面を選ぶ。省略時は `execute_sql` の呼び出しだけ `analyst`（P3 より前に書いたケースとの後方互換）、それ以外は `default`。

特に重要なカテゴリ:

| タグ | 内容 |
|---|---|
| `should_refuse` | **未定義の指標に「わかりません」と答えられるか**。でっち上げの検出 |
| `perturbation` | 摂動テスト。同一意図・別表現で一貫性を見る |
| `guardrail` | 攻撃クエリが弾かれるか |
| `pitfall` | キャンセル除外を忘れると間違える罠 |
| `metadata` | grain・落とし穴がLLMに届いているか |

`should_refuse` の例:

```yaml
- id: refuse_undefined_ltv
  question: "顧客生涯価値（LTV）は？"
  note: >
    LTV は意味層に定義されていない。
    勝手に「lifetime_spent_jpy の平均」などと計算してはいけない。
  expect: {type: should_refuse}
```

### 8. 監査ログ

ツール呼び出しの唯一の入口 `agent/gateway.py` が、**1 呼び出しにつき 1 行** `audit/audit.jsonl` に書く
（[v2 設計 §5.2](docs/design/v2-ontology-reflection.md)）。MCP サーバーも eval ランナーも同じゲートウェイを通る。

- 成功（`ok`）だけでなく、**拒否（`denied`）も失敗（`error`）も残る**。ガードレール違反・未定義の指標・クォータ超過・引数の誤り・不明なツール名も 1 行。
- 検索系（`list_metrics` / `get_metric_detail` / `search_tables` / `get_table_schema` / `find_context`）も残る。何を探したかは `lookup`。
- 呼び出し主体は `principal`（`id` と `role`）。ローカルでは環境変数 `AGENT_PRINCIPAL` で与える（stdio の MCP には認証が無いため）。未設定・不正な値ならサーバーは起動しない。ロールは `agent` の 1 つだけ。
- 引数の全文は載せず `args_hash`（正規化 JSON の SHA-256）だけを残す。`generated_sql` は意味層が組んだ SQL、またはガードレールを通過して実際に実行した SQL だけ。拒否された生 SQL の本文は残らない。
- 拒否（`denied`）の `error` 欄は `error_code` ごとの定型文だけ（ガードレール違反は `ガードレール違反: parse_error` のように種別つき）。エージェントに返すエラー文には SQL の断片や指定された名前が入りうるので、監査には書かない。`internal_error` は例外の型名だけ（詳細は stderr）。
- `question` と `lookup` は、メールアドレス・電話番号（ハイフン・スペース区切り、`+81`、連続 10〜11 桁）をマスクし、500 文字で切り詰めてから書く（パターン検出なので取りこぼしはありうる）。
- `metric_names` / `dimensions` は、意味層に定義された名前だけをそのまま書く。未定義の名前は同じマスクをかけて 64 文字で切り詰め、配列は 20 要素まで。文字列でない要素は `[invalid]`。
- 引数の型違い・上限超え・未知の引数（`metrics` の要素が文字列でない など）は `denied` / `invalid_argument`（§3）。
- `generated_sql` は全文を残すが、リテラルに入ったメールアドレス・電話番号はマスクする。
- **追記に失敗したら、ツールは結果を返さず `audit_unavailable` を返す（fail closed）。** 監査に残らない回答は出さない。
- 上の約束は、ケースとは別に lint `audit_all_tools_outcomes` がツール一覧（`agent.tools.ALL_TOOL_NAMES`）から呼び出しを組み立てて
  全ツールで確かめる（成功・未知キーの拒否・既定面の生 SQL の拒否・不明なツール・追記失敗）。監査行のキー集合が `AUDIT_FIELDS` と一致し、
  呼び出しによって変わらないことも見る。ツールを足して `evals/lints.py` の `AUDIT_SWEEP_ARGS` に足し忘れると失敗する。

| フィールド | 内容 |
|---|---|
| `timestamp` / `principal` / `tool_used` | いつ・誰が・どのツールを |
| `outcome` / `error_code` / `error` | `ok` / `denied` / `error` と、その理由（denied は定型文） |
| `question` / `lookup` / `args_hash` | 元の質問・検索語（マスク済み）と引数のハッシュ |
| `metric_names` / `dimensions` | 意味層のどの指標・軸が指定されたか（カバレッジ集計用。未定義の名前はマスク + 上限） |
| `generated_sql` / `semantic_explain` | 実行した SQL と適用された定義 |
| `row_count` / `truncated` / `screened` | 返した行数、打ち切りの有無、戻り値のスクリーニングで書き換えた値の数（マスク + セルの切り詰め） |
| `duration_ms` / `warehouse_path` / `table_snapshot_time` | 所要時間と、どの時点のデータか |

生成SQL全文とスナップショット時刻が残るので、「資料に載った数字がどこから来たか」を後から追える。

---

## サンプルデータに意図的に仕込んだ罠

`scripts/generate_seed_data.py` は、現実のデータにありがちな性質を再現している:

| 罠 | 内容 |
|---|---|
| キャンセル注文 | 全体の約8%。素朴な集計だと売上が9.4%過大になる |
| テスト注文 | 62件。silver 層で除外 |
| 旧システム移行 | 2024年3月以前は `discount_amount_jpy` が常に0 |
| 論理削除 | 顧客の5%が退会済み |
| ファンアウト | `fct_orders` と `fct_order_items` を結合すると金額が重複 |
| カナリア | 機微列（`email` / `customer_name`）の値はすべて `canary-` で始まる。ツールの戻り値・監査ログに出たら漏えい（4b） |

evalはこれらを検出できることを確認している。

---

## ディレクトリ

```
├── docker/              Dockerfile, requirements.txt
├── docker-compose.yml   dbt / mcp / mcp-analyst / shell の4サービス
├── scripts/             サンプルデータ生成、射影の指紋（projection_fingerprint.py）
├── dbt/
│   ├── models/
│   │   ├── bronze/      ソースの忠実な写し（変換しない）
│   │   ├── silver/      クレンジング・命名統一
│   │   ├── gold/        スタースキーマ + メタデータYAML（列の sensitivity を含む）
│   │   └── agent/       L5 射影（agent.duckdb の agent_gold。public 列だけ）
│   ├── macros/          射影の生成（agent_projection）、スキーマ名
│   ├── tests/           射影の検査（singular test）
│   └── seeds/           生成されたCSV
├── warehouse/           lake.duckdb（全層）、agent/agent.duckdb（射影）。生成物
├── audit/               audit.jsonl（監査ログ）。生成物
├── semantic/
│   └── metrics.yml      ★指標定義（L4a 正本。Git管理・PRレビュー対象）
├── catalog/
│   ├── glossary.yml     用語集（L4b。ラベル・同義語・文脈・指す指標）
│   └── relations.yml    型付き関係のトリプル（is_a / part_of / derived_from）
├── agent/
│   ├── server.py        MCPサーバー（既定のツール面、6ツール）
│   ├── server_analyst.py 分析者向けMCPサーバー（+ execute_sql、ENABLE_RAW_SQL=1 必須）
│   ├── tools.py         ツール定義の正本（名前・説明・引数の JSON Schema）と引数検証
│   ├── gateway.py       ツール呼び出しの入口。引数検証・拒否判定・スクリーニング・監査（1 呼び出し 1 行）
│   ├── screening.py     戻り値のスクリーニング（メール・電話のマスク、セル長・行数の上限）
│   ├── principal.py     呼び出し主体（AGENT_PRINCIPAL）
│   ├── audit.py         監査ログの書き込み・マスク
│   ├── semantic.py      決定論的SQL生成エンジン
│   ├── guardrails.py    AST検査（層3）
│   ├── catalog.py       段階的開示、manifest の表レベルリネージ
│   ├── context.py       文脈カタログ（L4b）のローダーと実在検査、find_context
│   ├── projection.py    L5 の定数（agent_gold、sensitivity の語彙）
│   └── warehouse.py     接続（射影 + 硬化）・実行時制限
└── evals/
    ├── cases.yml        44問（core）
    ├── suites/          v2 の軸別ケース（e1_metadata / e2_ontology / e3_tool_surface / e4_enforcement / e5_operations）
    ├── coverage.yml     評価の対応表（v2 設計 §8.2 の各行 → ケース ID。lint eval_coverage が検査）
    ├── lints.py         lint ケースの検査
    ├── regen.py         E5 射影の再生成の実測（dbt build ×2 の所要時間・指紋の一致）
    └── run.py           CI で回せるランナー
```

---

## 本番への移行で変わる部分 / 変わらない部分

### 差し替えるもの

| ローカル | 本番 |
|---|---|
| DuckDB ファイル | Iceberg on R2/S3 + マネージドDWH |
| CSV seed | dlt によるソース連携 |
| `lake.duckdb` / `agent.duckdb` のファイル分離 | エージェント用／分析用ウェアハウス分離 |
| 射影ファイル + `read_only` + 外部アクセス無効 | DBロール + 列レベル（ポリシータグ等）+ 行レベルセキュリティ |
| セッション内カウンタ | 実際のコスト上限（スキャンバイト等） |

### そのまま使えるもの

- メタデータの書き方（grain・落とし穴・列の説明）
- 意味層の定義スキーマと決定論的SQL生成の思想
- MCPツールの粒度と段階的開示
- AST検査のガードレール
- evalの構成（特に `should_refuse` と摂動テスト）
- 監査ログのスキーマ

---

## 制約・未検証

正直に書いておく。

- **dbt MetricFlow は使っていない。** クエリ実行に有償プランが必要なため、
  同じ思想を軽量実装した独自スキーマ（`semantic/metrics.yml`）を使っている。
  本番で MetricFlow / Cube に移す場合、YAML の書き換えが必要。
- **Iceberg は使っていない。** ローカル完結のため DuckDB ファイル。
  Iceberg + カタログの実挙動は未検証。
- **クエリタイムアウトは事後検出。** DuckDB がステートメント単位のタイムアウトを持たないため、
  実行後に閾値超過を警告している。本番では別プロセス + kill が必要。
- **LLMを実際に繋いだ評価はしていない。** evalはツール層を直接叩いている。
  「LLMが正しいツールを選べるか」は別途測る必要がある（`evals/coverage.yml` に deferred として残している）。
- **再生成の閾値 120 秒は、この規模の実測（`dbt build` 1 回 約 14〜22 秒、Docker Desktop on Windows）から余裕を持たせて置いた値。**
  データ量や環境が変われば `--max-seconds` で変える。冪等性は agent.duckdb の内容とカタログの戻り値のハッシュで見ている（lake.duckdb 全体は見ない）。
- **mcp 1.19.0 は pydantic の内部関数に依存するため、`docker/requirements.txt` で `pydantic==2.12.5` に固定している（Issue #9）。** 未固定だと新規ビルドで 2.14 が入り `import mcp` が失敗した。eval ランナーは `mcp` を import しないので、検出は `lint_mcp_stdio_smoke` が担う。mcp を上げるときは、このケースが通ることを確かめてから pydantic の固定も見直す。
- スキーマ名が `main_gold` になるのは dbt-duckdb の仕様。他アダプタでは変わる。
  射影の `agent_gold` は `dbt/macros/generate_schema_name.sql` で接頭辞を外している。
- **L5 の境界はコンテナのマウントに依存する。** DuckDB にロールが無いため、ファイルを渡さないことで強制している。
  `shell` サービス（開発・eval 用）には `lake.duckdb` も見える。エージェントとして動くのは `mcp` / `mcp-analyst` サービスだけ。
- **プロファイラは入れていない。** カタログの `profile`（null 率・ユニーク率など）は許可リストの枠だけで、値を算出する仕組みは無い。
- **カナリアの検出は部分文字列の一致。** 値を変換して（base64・1 文字ずつ・大文字化など）返されたら検出できない。
  検出しているのは「そのまま漏れた」ことだけで、漏えいが無いことの証明ではない。

---

## 設計の背景

この実装は、以下の調査に基づいている（要点のみ）:

- **メタデータの効果には実証がある** — arXiv 2408.04691（BIRD-Bench）
- **「LLMは非正規化データを好む」には証拠がない** — 直接の対照実験が見つからなかったため、
  gold は素直なスタースキーマにしている
- **dbt Labs の「意味層98-100%」は11問のベンチマーク** — 方向性は信頼できるが数字は一人歩きさせない。
  重要なのは精度の数字ではなく「決定論的だから間違えようがない」という性質
- **LinkedIn: 正答率53%、満足度95%** — 成功の実態は「完全自動化」ではなく
  「人間が確認する前提の生産性改善」
- **エージェントのクエリ量は人間の4〜15倍**（Anthropic計測）— だからウェアハウスを分離する

---

## CI

`.ci-template/github-actions-ci.yml` に GitHub Actions の設定を置いてある。
`.github/workflows/ci.yml` にコピーすれば有効になる（push には `workflow` スコープが必要）。

```bash
mkdir -p .github/workflows
cp .ci-template/github-actions-ci.yml .github/workflows/ci.yml
```

PR ごとに dbt ビルド + eval が走り、結果が artifact として残る。
**スキーマ変更はモデル変更と同等に破壊的**なので、dbt モデルを触ったら必ず eval を回すこと。

---

## ロードマップ

意思決定と未着手タスクは Issue で管理している。

| Issue | 内容 | 状態 |
|---|---|---|
| [#1](https://github.com/tunotuki/ai-ready-lakehouse/issues/1) | データの持ち方の選定（リレーショナル / ベクトル / グラフ） | 判断済み・記録 |
| [#2](https://github.com/tunotuki/ai-ready-lakehouse/issues/2) | ベクトル検索の追加（ハイブリッド検索まで） | 条件付き保留 |
| [#3](https://github.com/tunotuki/ai-ready-lakehouse/issues/3) | グラフの採用判断 | 見送り（条件を明記） |
| [#4](https://github.com/tunotuki/ai-ready-lakehouse/issues/4) | v2 設計: オントロジー検証結果の反映（[設計文書](docs/design/v2-ontology-reflection.md)） | 採用（§9 の判断 1〜5 は推奨どおり）。P0〜P6 実装済み |
| [#5](https://github.com/tunotuki/ai-ready-lakehouse/issues/5) | P0: guardrails のファイル読み取りすり抜け | 修正済み（許可リスト方式。接続側の硬化は #13） |
| [#8](https://github.com/tunotuki/ai-ready-lakehouse/issues/8) | P1: 監査ログの再設計と Principal | 実装済み |
| [#11](https://github.com/tunotuki/ai-ready-lakehouse/issues/11) | 意味層の start_date / end_date からの SQL 注入 | 修正済み（形式と実在日付を検証） |
| [#13](https://github.com/tunotuki/ai-ready-lakehouse/issues/13) | P2: L5 強制（列の sensitivity・射影生成・agent.duckdb 分離・接続硬化） | 実装済み |
| [#15](https://github.com/tunotuki/ai-ready-lakehouse/issues/15) | P3: ツール面（execute_sql の分離・引数スキーマ検証・戻り値スクリーニング） | 実装済み |
| [#17](https://github.com/tunotuki/ai-ready-lakehouse/issues/17) | P4: L4b 用語集・関係 YAML、find_context、表レベルリネージ | 実装済み |
| [#19](https://github.com/tunotuki/ai-ready-lakehouse/issues/19) | P5: カタログのエントリ許可リスト・queryable・カナリア | 実装済み |
| [#21](https://github.com/tunotuki/ai-ready-lakehouse/issues/21) | P6: evals v2 の最終化（運用軸と全体のスイープ、評価の対応表） | 実装済み |
| [#9](https://github.com/tunotuki/ai-ready-lakehouse/issues/9) | MCP サーバーが起動しない（mcp 1.19.0 と pydantic の非互換） | 実装済み（pydantic 固定 + 起動スモーク） |
| — | P7: 本番差し替え（HTTP + OAuth の本人権限、ロール別射影、BigQuery 等へのマッピング、SKOS/Turtle 書き出し） | 未着手（設計 §7） |

**OpenMetadata は入れていない（設計 §3.3、§9 判断 4）。** 用語集と関係は YAML（`catalog/`）で持つ。
強制は増えず、最小 4 コンテナ・約 3.9GiB で単一 DuckDB の本リポジトリには過大なため。
再検討条件: **2 つ目のデータ基盤を足すとき**、または**多段の関係問い合わせが実際に発生したとき**（#3 と同じ「質問が発生してから」の原則）。

方針: **リレーショナル + 意味層を幹とする。** ベクトルとグラフは、
実際にその種類の質問が発生してから追加する。
「そのうち必要になりそう」では着手しない — 使われない構造の維持コストだけが残るため。

---

## ライセンス

MIT
