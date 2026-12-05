# ai-ready-lakehouse

LLMエージェントが安全に問い合わせできるデータ基盤の**動く最小実装**。

Docker で `docker compose run --rm dbt && docker compose run --rm shell python -m evals.run` すれば、
サンプルデータの生成からエージェント経由のクエリ、評価まで一周する。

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
        bronze → silver → gold      ← メタデータ(grain/落とし穴)をYAMLに記述
                ↓
        意味層 (semantic/metrics.yml) ← 指標定義。Git管理、PRレビュー対象
                ↓ 決定論的SQL生成
        MCPサーバー (6ツール)         ← 三層ガードレール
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

# 3. dbt パイプライン実行（seed → bronze → silver → gold → テスト）
docker compose run --rm dbt

# 4. eval 実行
docker compose run --rm shell python -m evals.run
```

期待される出力:

```
  44/44 passed (100.0%)

  タグ別:
    guardrail            22/22
    should_refuse        4/4
    metadata             3/3
    ...
```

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
docker compose run --rm mcp    # stdio で待ち受け
```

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

### 3. MCPツール6個（40〜50個で品質劣化するため絞る）

| ツール | 役割 |
|---|---|
| `list_metrics` | 定義済み指標の一覧 |
| `get_metric_detail` | 指標の定義・使える軸 |
| `query_metrics` | **★主経路**。決定論的SQL生成 |
| `search_tables` | メタデータ検索（段階的開示 第1段） |
| `get_table_schema` | 1テーブルの詳細（第2段） |
| `execute_sql` | 逃げ道。信頼度警告が自動付与される |

### 4. 段階的開示（500テーブル問題）

スキーマ全体はコンテキストに入らない。
`search_tables` は name + 要約だけ返し、`get_table_schema` で選ばれた1テーブルの詳細を返す。

dbt Labs のベンチマークが98%を出したのは「スキーマ全体を投入した」からで、
dbt自身が「大規模では非現実的」と認めている。

### 5. 三層ガードレール

| 層 | 実装 |
|---|---|
| 層1: 接続 | `duckdb.connect(read_only=True)` |
| 層2: 実行時制限 | 行数1000・セッション100クエリ・LIMIT強制付与 |
| 層3: AST検査 | `sqlglot` で構文解析（`agent/guardrails.py`） |

層3が弾くもの:
- SELECT以外のステートメント
- **複文**（`SELECT 1; DROP TABLE x`）
- **トランザクション制御**（`ROLLBACK` で読み取り専用を回避する攻撃 — postgres-mcp が pglast で対策しているのと同じパターン）
- bronze/silver/raw へのアクセス（gold 層のみ許可）
- **gold スキーマ以外のテーブル参照**（許可リスト方式）。参照できるのは `gold` スキーマの識別子テーブル（`main_gold.fct_orders` など）と、同一クエリ内の CTE だけ。テーブル関数（`read_csv` / `read_parquet` / `glob` / `duckdb_tables()` など）、文字列リテラルやファイルパス風の名前（`'x.csv'`）、スキーマ無しの名前、catalog 修飾は、名前を列挙しなくてもすべて拒否される
- ファイル読み取り関数のスカラー位置での呼び出し（名前ベースの補助的な検査。`read_*` / `duckdb_*` / `pragma_*` など）

層3は多層防御の一枚で、単独の境界ではない。接続側の硬化（外部アクセスの無効化と設定のロック）は [v2 設計](docs/design/v2-ontology-reflection.md) の P2 で扱う。

**「プロンプトで禁止する」はアクセス制御にならない。** 必ずコードで強制する。

### 6. 信頼度の表示

意味層経由の結果には `semantic_explain`（適用された定義とフィルタ）が付く。
生SQLの結果には自動で警告が付く:

> ⚠️ このクエリは意味層を経由していません（生SQL）。集計ロジックは保証されていないため、数値を外部に出す前に SQL を確認してください。

### 7. eval — 「答えられないべき質問」を含む

`evals/cases.yml` に44問（ガードレールの攻撃・正常系 22 問を含む）。LinkedIn は133問で運用しているので、本番ではその規模に。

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

全クエリを `warehouse/audit.jsonl` に記録。生成SQL全文とスナップショット時刻を保存するので、
「資料に載った数字がどこから来たか」を後から追える。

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

evalはこれらを検出できることを確認している。

---

## ディレクトリ

```
├── docker/              Dockerfile, requirements.txt
├── docker-compose.yml   dbt / mcp / shell の3サービス
├── scripts/             サンプルデータ生成
├── dbt/
│   ├── models/
│   │   ├── bronze/      ソースの忠実な写し（変換しない）
│   │   ├── silver/      クレンジング・命名統一
│   │   └── gold/        スタースキーマ + メタデータYAML
│   └── seeds/           生成されたCSV
├── semantic/
│   └── metrics.yml      ★指標定義（Git管理・PRレビュー対象）
├── agent/
│   ├── server.py        MCPサーバー（6ツール）
│   ├── semantic.py      決定論的SQL生成エンジン
│   ├── guardrails.py    AST検査（層3）
│   ├── catalog.py       段階的開示
│   └── warehouse.py     接続・実行時制限・監査ログ
└── evals/
    ├── cases.yml        44問
    └── run.py           CI で回せるランナー
```

---

## 本番への移行で変わる部分 / 変わらない部分

### 差し替えるもの

| ローカル | 本番 |
|---|---|
| DuckDB ファイル | Iceberg on R2/S3 + マネージドDWH |
| CSV seed | dlt によるソース連携 |
| 単一DB | エージェント用／分析用ウェアハウス分離 |
| `read_only=True` | DBロール + 行レベルセキュリティ |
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
  「LLMが正しいツールを選べるか」は別途測る必要がある。
- スキーマ名が `main_gold` になるのは dbt-duckdb の仕様。他アダプタでは変わる。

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
| [#4](https://github.com/tunotuki/ai-ready-lakehouse/issues/4) | v2 設計: オントロジー検証結果の反映（[設計文書](docs/design/v2-ontology-reflection.md)） | 設計レビュー待ち |
| [#5](https://github.com/tunotuki/ai-ready-lakehouse/issues/5) | guardrails のファイル読み取りすり抜け | 修正済み（許可リスト方式。接続側の硬化は P2） |

方針: **リレーショナル + 意味層を幹とする。** ベクトルとグラフは、
実際にその種類の質問が発生してから追加する。
「そのうち必要になりそう」では着手しない — 使われない構造の維持コストだけが残るため。

---

## ライセンス

MIT
