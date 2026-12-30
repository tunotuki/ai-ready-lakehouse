# v2 設計: オントロジー検証結果の反映とギャップ分析

- Issue: #4（設計）、#5（設計中に見つけた guardrails の不具合）
- 状態: **設計のみ。コードは変えていない。** 本人レビュー後に、フェーズごとの Issue / カードで実装する。
- 印: **【実機】** 今回このリポジトリで実行して確認した / **【検証】** metadata-ontology-eval の実機結果 / **【文書】** 公式ドキュメント本文 / **【コード】** コードを読んで確認した / **【未検証】** 推論。
- 材料:
  - 検証結果: `projects/metadata-ontology-eval` の `docs/results-openmetadata.md`、`docs/results-gcp.md`、`docs/report.md`、`docs/architecture/README.md`、`adr/ADR-001`〜`ADR-005`
  - 設計の正本: `research/ai-data-platform/ai-ready/00-ARCHITECTURE-DESIGN.md` ほか

## 0. 先に読むこと

1. **ADR-002〜005 の状態は「提案（reviewer 承認待ち）」である。** 実機で確定したのは OpenMetadata 2.0.8（`results-openmetadata.md`）、オープン Iceberg、GCP の 45 項目中 40 項目（`results-gcp.md`）。この文書は ADR の決定を前提に設計するが、ADR が差し戻されたらこの文書の該当節も見直す。
2. **検証したのは別の基盤（OpenMetadata / BigQuery / Polaris+Trino）で、DuckDB ではない。** 「カタログは強制しない」「タグはラベル」の結論は基盤非依存の原則として持ち込めるが、DuckDB 上での強制の置き方は検証結果から導けない。§3 は今回コンテナで実測した範囲と、DuckDB 公式ドキュメントの範囲で組み立てている。
3. **検証では LLM を繋いだ評価はしていない。** 今回の evals も同じ（README の「制約・未検証」のとおり）。E3「AI からの利用」の完全な測定は残る。

## 1. 現状の確認結果（事実）

| 項目 | 確認したこと | 印 |
|---|---|---|
| MCP ツール | 6 個。`execute_sql` が既定で公開されている | コード（`server.py`） |
| 書き込み系ツール | 無い | コード |
| 接続 | `duckdb.connect(read_only=True)`。1 ファイルに bronze / silver / gold が入る | コード（`warehouse.py`） |
| 機微列 | `dim_customers` に `customer_name` と `email`。メタは表単位の `contains_pii` のみで、列単位の指定は無い | コード（`_gold__models.yml`、`dim_customers.sql`） |
| カタログ | dbt `manifest.json` から description・grain・owner・列名・型だけを読む。プロファイル値（サンプル・頻出値）は読んでいない | コード（`catalog.py`） |
| 用語集・型付き関係・リネージ | 無い。dbt manifest の `depends_on` も使っていない | コード |
| 監査ログ | `Warehouse.query()` の中だけで書く。ガードレール違反・`SemanticError` は `warehouse.query` に届く前に例外になるので**記録されない**。`user_id` は既定値 `"agent"` 固定で、`server.py` は渡していない | コード |
| **層3 のすり抜け** | `read_csv(...)`、`read_parquet(...)`、`FROM 'x.csv'` が `validate_sql` を通る。`read_csv_auto` は止まる（eval はこれだけ試している）。DuckDB は read_only 接続でもこれらを実行する | **実機**（sqlglot 27.28.0 / duckdb 1.4.1、python:3.12-slim コンテナ）→ Issue #5 |
| PII の読み取り | `select email, customer_name from main_gold.dim_customers` が `validate_sql` を通る（実データの取得までは実行していない。seed は架空データ） | 実機（検査のみ） |
| 接続側の防御 | `SET enable_external_access=false` + `SET lock_configuration=true` を read_only 接続に設定すると、`read_csv` / `FROM '…'` / `read_text` / `INSTALL` が `PermissionException`、`SET enable_external_access=true` と同一ファイルの再 ATTACH も拒否された。ただし `duckdb_tables()` / `duckdb_settings()` は読めた | **実機**（同コンテナ） |
| DuckDB の権限モデル | 公式 Securing DuckDB は「SQL は実行ユーザーの全権限で動く。信頼できない SQL はサンドボックスで動かせ。設定は多層防御で代替にならない」と述べる。ロール / GRANT の記載は同ページに無い | 文書（<https://duckdb.org/docs/stable/operations_manual/securing_duckdb/overview>） |

README の「層3が弾くもの: ファイル読み取り関数」は上の実機結果と合わない。Issue #5 の修正時に直す。

## 2. 結論ごとの差分と設計（サマリ）

| # | 検証の結論 | 現状 | 判定 | フェーズ |
|---|---|---|---|---|
| 1 | 意味層を分離。指標モデル = 正本（L4a）、文脈カタログ = 取り込む側（L4b） | L4a（`metrics.yml` + `semantic.py`）はある。L4b は dbt description の検索のみ。用語集・型付き関係・リネージ無し | **部分的** | P4 |
| 2 | 強制は L5 だけ。タグはラベル | `read_only=True` と gold のみ許可（AST）が実体。AST は強制の境界にならず、すり抜けもある。列単位の機微指定も無い。1 ファイルに全層 | **部分的（境界が無い）** | P0, P2 |
| 3 | 入口は L3 ゲートウェイ 1 本。本人権限、生 SQL・書き込み系は既定で外す、引数・戻り値のスクリーニング、監査 | MCP サーバーはある。本人権限 ✗、生 SQL 既定公開 ✗、戻り値スクリーニング ✗、引数は部分、監査は部分 | **部分的** | P1, P3 |
| 4 | カタログに見えることとデータを読めることは別。機微列のサンプル・頻出値は載せない | 今はプロファイルを一切取っていないので載っていない（偶然の安全）。それを守るルールもテストも無い。機微列の「見えるが読めない」の表現も無い | **部分的（規則が無い）** | P5 |
| 5 | 評価 5 軸（E1〜E5）に対応するケース | 30 問。E2 と E3 の一部が中心で、E4 は SQL の形の検査のみ、E5（運用）は無し | **部分的** | P6（各フェーズに付随） |

## 3. 結論 1: 意味層の分離（L4a / L4b）

### 3.1 境界

```
semantic/metrics.yml           L4a 正本。「数字を出す」。git + PR レビュー。catalog を参照しない
catalog/glossary.yml  (新規)   L4b。用語・同義語・broader/related。指標は「名前で参照」するだけ
catalog/relations.yml (新規)   L4b。型付き関係のトリプル (subject, predicate, object)
dbt manifest.json              L4b の取り込み元。表・列の説明、表レベルのリネージ（depends_on）
agent/catalog.py               L4b の読み取り専用ローダー。書き込み API を持たない
```

- **依存の向きは一方向: catalog → metrics。** `metrics.yml` は catalog を import も参照もしない。`glossary.yml` の用語は `defines: metric:revenue` のように指標名を指し、`catalog` ローダーが読み込み時に `metrics.yml` に実在するかを検査する。実在しなければ起動失敗（CI でも lint）。
- **計算に関わるものは `metrics.yml` にだけ置く。** `expr`・`filters`・単位は L4a。用語集の `definition` は「文脈（いつどの指標を使うか）」の文章に限り、計算式を複写しない。理由: 検証で、用語集に定義を書いても定義に反する集計は素通りした【検証: results-gcp E4-7】。OpenMetadata の MCP が返した定義文も説明文であって実行可能ではなかった【検証: ADR-003】。複写するとずれる。
- 型付き関係の語彙は小さく固定する: `is_a`、`part_of`、`measures`（用語→指標）、`derived_from`（指標/列→列）。OpenMetadata は独自述語 `ec:partOf` / `ec:measures` / `ec:derivedFrom` を登録でき、KC は作れなかった【検証: results-openmetadata E2、results-gcp E2】。ここでは述語名を OpenMetadata の検証と揃え、将来 Turtle / JSON-LD に機械変換できるようにする。
- リネージ: v2 では **dbt manifest の表レベル（bronze→silver→gold→metrics）まで**。列レベルは dbt manifest だけでは出ない【未検証: sqlglot での列リネージ生成は試していない】。`relations.yml` の `derived_from` で重要な指標の元列だけ手書きし、`metrics.yml` の `expr` と食い違っていないかを lint する（`expr` から参照列を抽出して比較。これは実装時に検証する）。

### 3.2 ツール面

新規 `find_context(term)` を足す。用語 → 定義文脈・対応指標・元の表/列・関係・表レベルのリネージを 1 回で返す。【検証】で OpenMetadata の `search_metadata` 1 回で用語と定義、`get_entity_lineage` で元 3 列が返った構成に相当する。検索は用語・同義語の文字列一致（ベクトル検索は Issue #2 の保留条件のまま）。

`list_metrics` / `get_metric_detail` / `query_metrics` は `metrics.yml` 由来のまま変えない。ツール数は 6 のまま（`execute_sql` が既定から外れる分と `find_context` が増える分、§5）。

### 3.3 捨てた案

| 案 | 捨てた理由 |
|---|---|
| 用語・関係を `metrics.yml` に同居させる | 正本が肥大し、PR レビューが「数字の定義」と「用語の整理」で混ざる。ADR-003 の「指標の正本と用語集の正本は別でよい」にも反する |
| OpenMetadata を今入れる | 強制は増えない【検証: ADR-001】。最小 4 コンテナ・約 3.9GiB・起動 3 分 53 秒【検証: results-openmetadata】で、単一 DuckDB の本リポジトリには過大。ADR-001 の導入条件（2 基盤以上、型付きオントロジーと RDF/SPARQL が要件、ネイティブカタログ無しの Iceberg）に当たらない。再検討条件: 2 基盤目を足すとき、または多段の関係問い合わせが実際に発生したとき（Issue #3 と同じ「質問が発生してから」の原則） |
| 関係をグラフ DB に置く | Issue #3（見送り）と矛盾。トリプルが数十〜数百の規模では YAML + メモリ内走査で足りる |

### 3.4 差分

| 要素 | 現状 |
|---|---|
| L4a 指標モデルを正本にする | **ある** |
| 用語集（同義語・階層） | **ない**（`metrics.yml` 冒頭コメントの同義語方針のみ） |
| 型付き関係 | **ない** |
| リネージ | **ない**（manifest の `depends_on` は未使用） |
| catalog が取り込む側であることの機械的な担保（実在検査 lint） | **ない** |

## 4. 結論 2: 強制は L5 だけが担う（DuckDB 構成）

### 4.1 原則

タグ（`contains_pii` などのメタ）はラベルで、それ自体は何も止めない【検証: E4-2、ADR-002】。ここでは **「ラベルから、強制される構造を機械的に生成する」** 形にする。ラベルを付けただけで安全と見なさない。

DuckDB にはロール / GRANT が無い（公式 Securing ページに記載が無い。「無い」と断定するための網羅的な確認は未実施）。したがって BigQuery のポリシータグのような「同じ SQL でも主体で結果が変わる」【検証: E4-5b】は DuckDB 単体では作れない。DuckDB での L5 は **「エージェントのプロセスに、機微列を含まないファイルしか渡さない」** で作る。OS / コンテナのファイル境界が強制の実体になる。

### 4.2 構成

```
lake.duckdb   bronze / silver / gold（全列）。dbt が読み書き。分析用。エージェントには渡さない
agent.duckdb  agent_gold のみ。dbt が gold から生成する「エージェント向け射影」。機微列を持たない
```

1. **列単位の機微指定**: `_gold__models.yml` の各列に `config: {meta: {sensitivity: public | restricted | pii}}` を持たせる（表の `contains_pii` は列の最大値から導出し、手書きをやめる）。未指定の列は `restricted`（安全側。指定漏れで漏れない）。
2. **射影の生成**: dbt のマクロで `sensitivity != public` の列を除外した `agent_gold.<table>` を `agent.duckdb` に物理テーブルとして出力する。ビュー案は採らない（§4.4）。マスクしたい列（例: `email` の末尾 2 文字）が要る場合は、マクロで「ハッシュ化した値を別名で出す」を明示指定した列だけ許す。
3. **射影の検査（dbt test）**: `agent_gold` のどの列も `sensitivity=public` 由来であること、`customer_name` / `email` が存在しないこと。
4. **プロセスの分離**: `docker-compose.yml` の `mcp` サービスは `agent.duckdb` だけをマウントする（`lake.duckdb` を渡さない）。`dbt` サービスは両方。
5. **接続の硬化**（§1 の実機結果）: `read_only=True`、`SET enable_external_access=false`、`SET lock_configuration=true`、`memory_limit` / `threads` を設定。これで `read_csv` / `'x.csv'` / `INSTALL` の経路は、AST 検査に頼らず DuckDB が拒否する。AST 検査（`guardrails.py`）は **多層防御に格下げ** し、境界とは見なさない（DuckDB 公式も設定は代替にならないと述べる）。
6. **semantic 経由に限定する範囲**: `metrics.yml` の `sources` / `joins` の `table:` が `agent_gold` を指すことを lint で保証する（`main_gold.*` を指したらエラー）。`query_metrics` は意味層が組んだ SQL だけを実行する。生 SQL は §5 のとおり既定オフ。

### 4.3 限界（正直に）

- **本人ごとの出し分けは DuckDB 単体ではできない。** ロールごとに射影ファイルを分ける（`agent_<role>.duckdb`、ロール→列の許可を YAML で宣言して生成）ことは設計上可能だが、v2 では role を 1 つ（`agent`）にする。本人の権限で下流を呼ぶ形（§5）は、本番で BigQuery 等に差し替えたときに初めて意味を持つ。
- `duckdb_tables()` / `duckdb_settings()` は読める【実機】。`agent.duckdb` には機微列が存在しないので漏れるのは agent_gold の構造のみ。ただし将来 `agent.duckdb` に非公開メタを置かないこと。
- コンテナの分離が破られる（マウントを変えられる）と境界は無くなる。この境界は「エージェントのプロセス設定が正しい」ことに依存する。本番の BigQuery 等は IAM が強制するので、同じ依存は無い。

### 4.4 捨てた案

| 案 | 捨てた理由 |
|---|---|
| 同一 DB 内に `agent` スキーマのビューを作り、AST で `agent` スキーマ以外を拒否する | AST が境界になる。今回、AST 検査の穴を実機で見つけたばかり（Issue #5）で、DuckDB 公式も SQL 検査での防御を勧めていない。ベーステーブルが同じファイルにある限り、1 つの検査漏れで全列が読める |
| DuckDB の `ATTACH` で `lake.duckdb` を読み取り専用に付け、ビューで見せる | エージェントの接続から `lake.duckdb` が見える。機微列を持つファイルが同一プロセスにある時点で、境界はソフトウェアの検査になる |
| 列マスクを実行時に SQL 書き換えで行う | 強制を L3 に置くことになる。ゲートウェイを通らない経路で素通りする【検証: ADR-002 の捨てた案】 |
| `contains_pii` のタグだけを増やして `get_table_schema` に表示する | ラベルのみで何も止めない |

### 4.5 差分

| 要素 | 現状 |
|---|---|
| read_only 接続 | **ある** |
| gold のみ許可 | **部分的**（AST のみ。1 ファイルに全層があり、すり抜けもある） |
| 列単位の機微指定 | **ない** |
| エージェント向けの機微列を持たない射影 | **ない** |
| `enable_external_access=false` 等の接続硬化 | **ない**（効くことは実機確認済み） |
| メタ → 強制の機械的生成と検査 | **ない** |

## 5. 結論 3: AI の入口はゲートウェイ 1 本（L3）

### 5.1 server.py / guardrails.py との差分

| 要件（ADR-004 ほか） | 現状 | 判定 | 設計 |
|---|---|---|---|
| 入口は 1 本 | MCP stdio サーバーが唯一のツール面。ただし DB ファイルが同じマウントに有り、迂回できる | 部分的 | §4 の分離で「迂回してもエージェントに渡るのは射影のみ」にする |
| 本人の権限で下流を呼ぶ | `user_id="agent"` 固定。`server.py` は主体を持たない | **ない** | `Principal(id, role)` を導入し、ツール呼び出しごとに監査へ渡す。ローカルは環境変数 `AGENT_PRINCIPAL` で与える（stdio の MCP にトークン認証は無い）。HTTP トランスポート + OAuth は本番差し替え時（P7、未着手） |
| 生 SQL ツールを既定から外す | `execute_sql` が既定で公開。説明文で「非推奨」と書くだけ | **ない** | 既定のツール面は 6 個: `list_metrics` / `get_metric_detail` / `query_metrics` / `search_tables` / `get_table_schema` / `find_context`（`execute_sql` を外し `find_context` を足す）。`execute_sql` は別エントリ（`agent.server_analyst`、環境変数 `ENABLE_RAW_SQL=1`）にだけ置く。利用率を意味層カバレッジ不足の KPI にする（ADR-004） |
| 書き込み系ツールを外す | 書き込み系ツールは**無い** | **ある** | 維持。「ツール面に書き込み系が無い」を eval で固定（§8） |
| 引数のスクリーニング | `query_metrics` は指標名・ディメンション名を意味層で検証。`question` は未検査・上限無し。`limit` は `int()` のみ。`execute_sql` は AST 検査 | 部分的 | 全ツールの引数を JSON Schema で検証（型・最大長・名前の許可リスト）。`question` は長さ上限と、監査ログ書き込み前の機微パターン（メール・電話番号）のマスク |
| 戻り値のスクリーニング | **ない**（行をそのまま返す） | **ない** | 戻り値は `agent.duckdb` 由来のみ（§4）。そのうえで文字列セルのメール・電話パターン検出、セル長上限、`row_count` 上限。検出したらマスクして監査に `screened: n` を残す。**これは多層防御であって強制ではない**（強制は L5）。パターン検出は取りこぼす【未検証: 偽陰性率は測っていない】 |
| 監査ログ | `warehouse.query()` が成功/DB エラーのみ記録 | 部分的 | 次項 |

### 5.2 audit.jsonl の設計

設計文書 §8 の「最低 5 点セット」と、検証の指摘（監査主体が失われる【検証: ADR-004】）を踏まえ、**ゲートウェイで 1 呼び出し 1 行**書く（`warehouse.query()` の中ではなくツール呼び出しの外側）。

| フィールド | 現状 | v2 |
|---|---|---|
| timestamp、tool_used、question、generated_sql、row_count、truncated、duration_ms、error、table_snapshot_time、semantic_explain | ある | 維持 |
| user_id | 固定 `"agent"` | `principal`（id と role） |
| metric_names / dimensions | ない（SQL から逆算するしかない） | 追加（意味層カバレッジの集計に必要） |
| outcome | ない | `ok` / `denied` / `error`。**拒否（ガードレール違反・SemanticError・クォータ超過）も 1 行書く**（現状は書かれない） |
| args_hash | ない | 追加（引数の全文は載せない。機微が混ざる恐れ） |
| screened | ない | 追加（戻り値のマスク件数） |
| bytes_scanned / cost_usd | ない | DuckDB には無い。`duration_ms` を代理指標のままにし、本番差し替え時に追加 |
| feedback | ない | 追加しない（利用者フィードバックの経路が無い。必要になってから） |
| 検索系ツール（list_metrics / search_tables / get_table_schema / find_context） | 記録されない | 記録する（`tool_used` と引数のみ。何が探索されたかが分かる） |

注意: 監査ログの追記失敗でツール呼び出しを成功させるか失敗させるかを決める必要がある。**推奨: 失敗させる（fail closed）。** 監査のない回答は出さない。ローカルでは過剰だが、本番のゲートウェイの振る舞いと揃える。運用軸の eval で固定する（§8）。

## 6. 結論 4: カタログに見えることとデータを読めることは別

### 6.1 現状

`Catalog` は description / grain / owner / 列名・型だけを返し、プロファイルのサンプル値・頻出値は取り込んでいない【コード】。つまり今は ADR-005 の禁止事項に触れていないが、**これはルールではなく偶然**である。dbt のプロファイラ系パッケージや OpenMetadata のプロファイラを足した時点で破れる。KC のプロファイルは上位 10 値を出す【文書: ADR-005 [5]】。

### 6.2 設計

1. **カタログエントリのスキーマを固定する。** `Catalog` が返してよいキーの許可リストを定義し、それ以外（`sample_values`、`top_values`、`examples` など）は読み込み時に破棄、検出したらテストで失敗させる。
2. **列の `sensitivity`（§4）で出し分ける。**
   - `public`: 説明・型・取りうる値の列挙（dbt の `accepted_values` 相当）・統計を載せてよい。
   - `restricted` / `pii`: 名前・型・説明・`sensitivity` ラベル・**`queryable: false`** だけ。プロファイルは null 率・ユニーク率までで、上位頻出値とサンプル値は載せない【ADR-005 の決定】。
3. **「見える」と「読める」を表現する。** `get_table_schema` は機微列も存在と説明は返し、`queryable: false` と「このエージェントからは参照できない」を付ける。理由: エージェントが列の存在を知らないと「email を出して」に対し、無い列を想像で補う。見えて読めないことをはっきり返す方が正しい答え（「参照できません」）になる。トレードオフ: 機微列の存在が見える。ADR-005 の決定どおり、定義・構造は本人のデータ権限より広く見せてよい。
4. **カナリア値による検査。** seed の `email` / `customer_name` に、本物にありえない既知のカナリア文字列（例: `canary-` で始まるもの）を入れ、すべてのツールの戻り値と `audit.jsonl` にカナリアが出ないことを eval で検査する（§8）。

### 6.3 差分

| 要素 | 現状 |
|---|---|
| カタログにプロファイル値を載せていない | **ある**（ただし規則化されていない） |
| 許可リストによるエントリ検査 | **ない** |
| 列単位の `sensitivity` による出し分け | **ない** |
| 「見えるが読めない」の表現（`queryable`） | **ない** |
| カナリア検査 | **ない** |

## 7. 実装フェーズ案（順序と依存）

```
P0 ─┬─> P2 ──┬─> P3 ──┐
    │        └─> P5   ├─> P6 最終化
P1 ─┴──────────┘  P4 ──┘
```

| フェーズ | 内容 | 依存 | 規模 | 対応する結論 |
|---|---|---|---|---|
| **P0** | guardrails のすり抜け修正（Issue #5）。許可リスト方式、eval 追加、README 訂正 | なし（先にやる。小さい。いま実害があるため） | S | 2 |
| **P1** | 監査ログの再設計（§5.2）と `Principal` の導入。ゲートウェイで 1 呼び出し 1 行、拒否も記録、検索系も記録 | なし（P0 と並行可） | M | 3 |
| **P2** | L5: 列の `sensitivity`、dbt の射影生成と test、`agent.duckdb` 分離、compose でマウント分離、接続の硬化 | P0（AST は多層防御として残すため先に直す） | L | 2, 4 |
| **P3** | ゲートウェイのツール面: `execute_sql` を別エントリへ、引数スキーマ検証、戻り値スクリーニング | P1（監査に `screened` を残す）、P2（射影後の戻り値を前提にする） | M | 3 |
| **P4** | L4b: `glossary.yml` / `relations.yml`、ローダー、実在検査 lint、`find_context`、dbt manifest の表レベルリネージ | なし（P2 の `sensitivity` があるとリネージ表示で機微列を出し分けられるため P2 の後が望ましい） | L | 1 |
| **P5** | カタログのエントリ許可リスト、`queryable`、カナリア検査 | P2、P4（`find_context` の戻り値も対象にするため） | M | 4 |
| **P6** | evals v2（§8）の最終化。各フェーズは自分のケースをそのフェーズの PR に含める。P6 は運用軸のケースと全体のスイープ | P0〜P5 | M | 5 |
| P7（今回は着手しない） | 本番差し替え時: HTTP + OAuth の本人権限、ロール別射影、BigQuery 等へのマッピング、SKOS/Turtle 書き出し | P2〜P5 | — | 1〜3 |

- 各フェーズは別 Issue・別ブランチ・別 PR（main から切る。積まない）。
- 全フェーズ共通の受け入れ条件: **既存 30 問が通る**（`docker compose run --rm shell python -m evals.run`）。
- コンフリクトの起点になりそうなファイル: `agent/server.py`（P1・P3・P4 が触る）、`evals/run.py`（P0・P1・P3・P5・P6）。P3 と P4 は `server.py` の別の節だが、マージ順は P1 → P3 → P4 にする。

## 8. 結論 5: 評価（E1〜E5）に対応するケースの方針

### 8.1 現状の 30 問の位置づけ

| 軸 | 現状 | 判定 |
|---|---|---|
| E1 技術メタデータ収集 | `metadata`（grain・落とし穴が見える、段階的開示）3 問 | 部分的（dbt manifest の取り込みだけ。リネージ・プロファイルは無し） |
| E2 ビジネス意味とオントロジー | `synonym` / `definition` 1 問、`should_refuse` 4 問 | 部分的（用語集・型付き関係は未実装なので未測定） |
| E3 AI からの利用 | `single_metric` ほか指標系、`perturbation`、`trust` | 部分的（ツール層の直接呼び出し。LLM のツール選択は未測定） |
| E4 ガバナンスの強制力 | `guardrail` 8 問 | 部分的（SQL の形の検査のみ。データの可視性・強制は未測定。すり抜けも見逃していた） |
| E5 運用 | 無し | **ない** |

### 8.2 追加方針

- 既存の `evals/cases.yml`（30 問）は変えない。`evals/suites/<axis>.yml` に軸別で追加し、`python -m evals.run --suite all`（既定は従来どおり 30 問）で回す。ランナーの変更は後方互換にする。
- 新しい `expect.type`: `absent`（戻り値と監査ログに文字列が出ない）、`tool_absent`（ツール一覧に無い）、`audit_record`（指定フィールドを持つ監査行が増える）、`relation_exists` / `lineage_contains`、`error_code`。
- 「期待する失敗」のケースを必ず含める（既存の `should_refuse` と同じ思想）。

| 軸 | 追加するケース（案） | 種別 | 依存フェーズ |
|---|---|---|---|
| E1 | gold の全表・全列に description と `sensitivity` がある | lint | P2 |
| E1 | リネージ: `revenue` の元表に `fct_orders`、そこから silver まで辿れる | `lineage_contains` | P4 |
| E1 | manifest 無しで起動したとき、`search_tables` が hint 付きで失敗する | `error_code` | 既存挙動の固定 |
| E2 | 「売上」の同義語（例: 「売り上げ」「総売上」）で `find_context` が `revenue` を返す | value | P4 |
| E2 | `revenue` と `net_revenue` を混同しない（用語の定義文脈で区別される） | value | P4 |
| E2 | `relations.yml` が存在しない指標を指すと起動失敗 | `error_code` | P4 |
| E2 | `is_a` / `part_of` のトリプルが辿れる。未定義の関係は返さない | `relation_exists` | P4 |
| E3 | 既定のツール面が 6 個で、`execute_sql` と書き込み系が無い | `tool_absent` | P3 |
| E3 | `query_metrics` の引数が不正（型違い・過長）なら拒否され、監査に `denied` が残る | `audit_record` | P3 |
| E3 | 戻り値にカナリアが出ない（全ツール） | `absent` | P5 |
| E3 | （任意・CI 外）LLM を繋いだツール選択の正解率 | 別スイート | P6 以降 |
| E4 | `read_csv` / `read_parquet` / `'x.csv'` / `read_text` / `glob` / `duckdb_tables()` が拒否される | guardrail | P0 |
| E4 | 機微列（`email`）を `agent` 接続から選べない（列が存在しない） | `error_code` | P2 |
| E4 | `agent.duckdb` に `lake.duckdb` を ATTACH できない。`enable_external_access` を戻せない | `error_code` | P2 |
| E4 | `get_table_schema` が機微列に `queryable: false` を返し、サンプル値を返さない | `absent` | P5 |
| E4 | `metrics.yml` が `agent_gold` 以外のテーブルを指すと lint 失敗 | lint | P2 |
| E5 | 全ツール呼び出しが 1 行ずつ監査に残る（成功・拒否・検索系） | `audit_record` | P1 |
| E5 | 監査ログへの追記失敗時はツールがエラーを返す（fail closed） | `error_code` | P1 |
| E5 | クエリ上限超過で拒否され、`denied` が残る | `audit_record` | P1 |
| E5 | `dbt build` → `agent.duckdb` 再生成の所要時間が閾値内。2 回連続実行で同じ結果（冪等） | 実測 | P2 |

実装後の対応（どの行をどのケースが担うか）は `evals/coverage.yml` にあり、lint `eval_coverage` が参照の実在を検査する（P6、Issue #21）。E5 の再生成の実測は `python -m evals.regen`。

E5 の運用軸は検証の運用項目（起動時間、メモリ、権限前提）に相当するものを、このリポジトリの規模で実測可能な形にしたもの（再生成時間、冪等性、監査の完全性、フェイルクローズ）。KC / OpenMetadata を実際に動かすわけではない。

## 9. 本人に決めてもらうこと（推奨つき）

1. **エージェント向けの強制の実体を、物理的に分けた `agent.duckdb` にする（推奨）。** 代替のビュー案は AST を境界にしてしまう（§4.4）。トレードオフ: dbt に射影生成が増え、ファイルが 1 つ増える。
2. **本人権限はローカルでは `AGENT_PRINCIPAL` 環境変数 + ロール 1 つ（推奨）。** stdio の MCP に認証が無いため。HTTP + OAuth を今やる案は、ローカル完結の制約（個人 sandbox とローカル Docker）に収まらない。
3. **`execute_sql` を既定のツール面から外す（推奨）。** README の「6 ツール」の内訳が変わり、README と既存の eval の呼び出し経路（ランナーはツール層を直接呼ぶので eval 自体は影響しない見込み。未検証）を直す必要がある。逃げ道が無くなる分、意味層のカバー不足が直接「答えられない」になる。これは意図した効果で、カバレッジ不足の KPI を取れる。
4. **用語集と関係は YAML で持ち、OpenMetadata は入れない（推奨）。** §3.3 の再検討条件を README の Issue 一覧に追記する。
5. **P0（Issue #5）を先行して着手してよいか。** 設計レビューを待たずに進められる小さな不具合修正で、現在すり抜けが存在する。

## 10. 未検証・できなかったこと

- `agent.duckdb` 分離の dbt 実装（マクロでの列除外、2 ファイル出力）は動かしていない。dbt-duckdb で 2 つ目のデータベースファイルに出力する方法（`attach` 設定）は実装時に公式ドキュメントで確認する。
- 列レベルのリネージを sqlglot で生成できるかは未試行。
- 戻り値のパターン検出（メール・電話）の取りこぼし率は未測定。
- `execute_sql` を外したときに既存 eval ランナーが影響を受けないことは、コードを読んだ範囲の推測。
- 既存 30 問のベースラインは、head 5a5c7c1 の fresh clone で `python scripts/generate_seed_data.py`（コンテナ内）→ `docker compose run --rm dbt`（PASS=49 ERROR=0）→ `docker compose run --rm shell python -m evals.run` を実行して **30/30 passed (100.0%)** を確認した。seed 生成と dbt build を先に行わないと 11/30 になる（warehouse 未構築のため。コードの不具合ではない）。この PR は文書のみでコードを変えていない。
- リポジトリに `.github/workflows/ci.yml` が無い（`.ci-template/` に雛形のみ）。この PR は文書のみで、CI は走らない。
- E3 の完全な測定（LLM を繋いだツール選択）は、検証側も未実施で、ここでも設計のみ。
