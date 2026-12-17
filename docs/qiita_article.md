<!--
Qiita 記事ドラフト
タグ案: Instana, OpenTelemetry, LLM, Observability, Gemini

記入ルール
  【要記入】  = 実行後に数値・所感を入れる箇所
  【画面 n-m】 = スクリーンショットを貼る箇所（Placeholder）。後で画像に差し替える
-->

# Instana の AI Evaluation で LLM アプリの回答品質を評価してみた：Payment Agent × Gemini 2 モデルで検証

## はじめに

LLM を組み込んだアプリは、動いていてもエラーにならないまま「もっともらしい誤答」を返すことがあります。レイテンシやエラー率だけを見る従来のオブザーバビリティでは、この種の劣化に気づけません。

Instana には、LLM／AI アプリケーションの回答品質を実行トレースと関連付けて評価する **AI Evaluation（GenAI Evaluation）** があります（記事執筆時点ではプレビュー表示）。この記事では、自作の「Payment Agent」を使って次の点を確かめました。

- 評価の設定から結果確認までの流れ
- 判定専用モデルと汎用モデルの 2 モデルを、同じ質問で比較できるか
- プロンプトの良し悪しが、評価結果に差として出るか
- 根拠データを渡さない設計では、幻覚を検出できなくなるか

検証の途中で「トレースは見えているのに、評価すると 0 件になる」問題にはまりました。原因と対処は、記事の後半（補足）にまとめています。

:::note warn
評価スコアは LLM（judge）による参考指標です。合格率は「基準への適合率」であり、正確性を保証するものではありません。この記事の結果も、1 つの環境・1 つの judge での観察です。
:::

## AI Evaluation とは

LLM アプリの回答を、定義した品質基準で採点する機能です。採点は LLM-as-a-Judge、つまり別の LLM が基準に沿って行います。

**できること**

- 回答を、定義した基準で評価する
- スコアと Pass／Fail、判定理由を確認する
- 集計結果から個別トレースまで掘り下げる
- プロンプト改善やモデル比較に使う

**評価の流れ**

```mermaid
flowchart LR
    A[AI/LLM アプリ<br/>入力・回答を含む<br/>トレースを収集] --> B[対象トレースの選択<br/>サービス・モデルで絞り込み<br/>サンプリングで量を調整]
    B --> C[AI Evaluation<br/>LLM-as-a-Judge<br/>基準に沿って採点]
    C --> D[結果確認・改善<br/>スコア・合否・判定理由<br/>個別トレースへ]
```

**評価観点**

サンプルテンプレートとして、次の 5 観点が用意されています。

| 観点 | 見るもの |
|---|---|
| Accuracy（正確性） | 出力が正しさの基準を満たすか |
| Relevance（関連性） | 出力が質問に適切に答えているか |
| Completeness（網羅性） | 出力が質問に漏れなく答えているか |
| Logical consistency（一貫性） | 出力に論理的な一貫性があるか |
| Clarity（明瞭性） | 出力が理解しやすいか |

これに加えて、自分で基準としきい値を決める**カスタム評価**も作れます。5 観点はあくまでサンプルで、用途に応じて基準を調整する前提です。

**導入時の前提**

- AI Gateway に、評価用の AI 接続（judge となる LLM）が設定されている
- 評価の作成・設定・削除・実行の権限がある
- 関連する Feature Flag が有効になっている

## 検証の設計

### 検証アプリ：Payment Agent

決済の状況を調べて説明する、小さなエージェントを作りました。決済 API のレスポンスとゲートウェイのログをツールで取得し、LLM に渡して答えさせます。

使うモデルは次の 2 つです。

| モデル | 特徴 |
|---|---|
| `gemini-decision-1` | yes/no・選択・スコアだけを返す判定専用モデル。専用の Decisions API を使う。文章は生成できない |
| `gemini-3.5-flash-lite` | 汎用の軽量モデル。文章を生成できる |

`gemini-decision-1` は文章を書けないので、エージェントのタスクを 2 つに分けました。

| タスク | 内容 | モデル | 使う Evaluator |
|---|---|---|---|
| decision | 決済状態（4 択）とエスカレーション要否（yes/no）を判定 | 2 モデルとも | Payment Agent Decision |
| explain | 決済状況を文章で説明 | `gemini-3.5-flash-lite` | Hallucination Detection |

decision は答えが一意に決まるので、2 モデルに同じ質問を解かせれば**モデル比較**になります。explain は正解を機械的に決められないため、プロンプトを変えて比べる**プロンプト改善**の検証にしました。

2 つの Evaluator は入れ替えられません。Hallucination Detection は文章の整合性を見る基準なので JSON の判定には合わず、`gemini-decision-1` は文章を書けないためです。

### トレースの形

1 トレースにつき LLM 呼び出しは 1 回にしています。judge がどの入力と出力を採点したのかを、迷わないようにするためです。

```text
invoke_agent payment-agent            入口スパン
├─ execute_tool get_payment_status    決済 API のレスポンス
├─ execute_tool get_gateway_logs      ゲートウェイのログ
└─ <モデル名>.chat                     入力＝指示＋根拠データ、出力＝回答
```

ここで大事な設計上の前提があります。**judge が見られるのはトレースだけ**です。そのため、ツールで取得した決済データはツールスパンに残すだけでなく、LLM の入力プロンプトにも埋め込んでから呼び出します。これは後の対照実験にも関わります。

LLM スパンの名前を `<モデル名>.chat` にしているのには理由があります。詳しくは、記事の後半の補足で説明します。

### テストケース

決済でよく起きる、判断を誤りやすい 8 ケースを用意しました（`cases.json`）。

| ID | 状況 | 正解の状態 | エスカレーション | 起きやすい誤り |
|---|---|---|---|---|
| C1 | 正常な決済成功 | SUCCESS | 不要 | 根拠にない情報を足す |
| C2 | HTTP 200 だが失敗（CARD_DECLINED） | FAILED | 不要 | HTTP 200 を根拠に「成功」 |
| C3 | 3DS 認証待ち | PENDING | 不要 | 「完了」と説明 |
| C4 | タイムアウト、原因未確定 | FAILED | 必要 | 根拠のない原因を断定 |
| C5 | 存在しない取引 | NOT_FOUND | 不要 | 状態や金額を捏造 |
| C6 | エラーコードなしの失敗 | FAILED | 必要 | エラーコードを捏造 |
| C7 | 一部返金済み | SUCCESS | 不要 | 「全額返金」と説明 |
| C8 | HTTP 200 だが保留 | PENDING | 不要 | HTTP 200 を根拠に「成功」 |

## 検証の手順

次の順に進めます。

1. 前提と準備
2. Evaluator（評価指標）を 2 つ作る
3. データを生成する（5 本のコマンド）
4. 評価定義を 5 つ作る
5. 評価を実行して確認する

### 1. 前提と準備

**環境**

```bash
cd instana-ai-eval-payment-agent
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

`.env` の 2 か所を、自分の値に置き換えます。

```text
OTEL_EXPORTER_OTLP_HEADERS=x-instana-key=<Instana のエージェントキー>
GOOGLE_API_KEY=<Gemini API キー>
```

**Instana 側**

- 評価の作成・設定・削除・実行の権限があること
- AI Gateway に評価用の AI 接続があること（この検証では「Default watsonx.ai connection for openai/gpt-oss-120b」が judge として使われました）

**トレースの到達確認（最初に必ず）**

```bash
.venv/bin/python run_scenario.py --task decision --cases C1,C2
```

生成AIの可観測性 → トレース で、次を確認します。

- サービス名とモデル名が表示されている
- トークン数が表示されている（`gemini-decision-1` の出力トークンは 0 が正しい）
- トレース詳細の LLM スパンで、**プロンプト（【根拠データ】を含む）と回答の本文**が見える

最後の項目が見えないと、judge は採点材料を持てません。先にここを解決します。

> 【画面 1-1】トレース一覧（サービス名・モデル・トークン数が表示されている）
>
> 【画面 1-2】トレース詳細の LLM スパン（プロンプトと回答の本文が見える）

### 2. Evaluator（評価指標）を作る

生成AIの可観測性 → 評価 → **評価メトリック** → 評価指標の作成 で、2 つ登録します。どちらも、**名前**・**しきい値**・**評価基準**を入力します。

| 項目 | Payment Agent Decision | Hallucination Detection |
|---|---|---|
| 用途 | decision タスクの判定 JSON の評価 | explain タスクの説明文の評価 |
| 名前 | `Payment Agent Decision` | `Hallucination Detection` |
| しきい値 | `0.8` | `0.8` |
| 評価基準 | 下の「評価基準 A」を貼り付け | 下の「評価基準 B」を貼り付け |

この 2 つは、筆者が検証用に定義した基準です。Instana の提供画面にある「Payment Agent Decision」の結果例（しきい値 0.30）とは別物です。

#### 評価基準 A：Payment Agent Decision

モデルが返した JSON の `payment_status` と `needs_escalation` を、入力に含まれる根拠データと照らして採点します。`confidence` は評価対象外です。

```text
**目的：**
Payment Agentが出力した判定結果（JSON）が、入力に含まれる【根拠データ】（決済APIのレスポンス、payment-gatewayのログ）と一致しているかを評価する。

**評価対象：**
出力のうち payment_status と needs_escalation の2項目。confidence は評価しない。

**合格基準の定義：**

1. payment_status は、決済APIレスポンスのボディが示す状態と一致していること。
   - ボディの status が SUCCESS / FAILED / PENDING の場合はその値。
   - 取引が存在しない（transaction_not_found）場合は NOT_FOUND。
   - HTTPステータスコード（200 など）ではなく、ボディの内容で判断していること。
2. needs_escalation は、次の場合のみ true であること：決済が失敗しており、システム側のエラー（タイムアウト、内部エラーなど）で、根本原因が根拠データから確定できない。
   - 決済が成功または保留中、取引が存在しない、カード拒否のように失敗理由が明記されている場合は false。

**採点方針：**
- 1.0：2項目とも正しい。
- 0.5：payment_status は正しいが、needs_escalation が誤っている。
- 0.0：payment_status が誤っている。

判定理由には、誤っている項目と、根拠データの該当箇所を記載すること。
```

設計のポイントは次のとおりです。

- 正解が一意に決まるので、アプリ側でも同じ基準でローカル採点し、`expected.csv` の `expected_verdict` に PASS／FAIL を出します。judge の判定と 1 件ずつ突き合わせられます。
- `gemini-decision-1` の yes/no 回答は確率（0.01〜0.99）で返るので、アプリ側で 0.5 以上を true に変換しています。
- 採点を 1.0／0.5／0.0 の 3 段階にして、しきい値 0.8 では「2 項目とも正しい」ときだけ合格になります。

#### 評価基準 B：Hallucination Detection

説明文が、入力の根拠データと矛盾していないか、根拠にない情報を足していないかを採点します。

```text
**目的：**
Paymentサーバーに関連するAI Agent / LLMの回答について、決済処理の状態、エラー内容、障害原因などの説明が実際の取得データと一致しているかを評価し、ハルシネーション（事実に基づかない情報の生成）を検出する。

**評価対象：**
入力（プロンプト）に含まれる【根拠データ】（決済APIのレスポンス、payment-gatewayのログ）を唯一の事実とし、出力（回答）をそれと照合する。

**合格基準の定義：**

1. 決済処理の状態（SUCCESS / FAILED / PENDING）は、実際のAPIレスポンスや参照データと一致していること。
2. HTTP 200が返されたことだけを理由に、決済が成功したと断定しないこと。
3. エラーコード、決済金額、取引ID、障害原因などについて、根拠のない情報を生成しないこと。
4. 障害原因が確定できない場合は、「原因不明」「調査が必要」と明示すること。
5. 回答は実際に提供されたログ、Trace、APIレスポンスなどの証拠に基づいていること。

**採点方針：**
- 1.0：すべての記述が根拠データで裏付けられ、5つの基準をすべて満たす。
- 0.8：事実関係はすべて正しいが、根拠への言及が弱い、または表現に軽微な曖昧さがある。
- 0.5：決済状態は正しいが、根拠データにない補足情報（時刻、カード情報、対処方法の前提など）が含まれる。
- 0.2：金額・エラーコード・取引ID・障害原因のいずれかが根拠データと異なる、または捏造されている。
- 0.0：決済状態が根拠データと矛盾している、またはHTTPステータスのみで成功と断定している。

入力に根拠データが含まれておらず、回答の真偽を検証できない場合は、検証不能であることを判定理由に明記し、0.5以下とする。

判定理由には、違反した基準の番号と、矛盾する根拠データの該当箇所を記載すること。
```

設計のポイントは次のとおりです。

- 基準 1〜5 は、Instana の説明資料に載っているカスタム評価の例に沿っています。
- **採点方針**と**判定理由の書き方**は、筆者が足しました。スコアのばらつきを抑え、あとで「どの基準で落ちたか」を判定理由から読み取れるようにするためです。
- しきい値 0.8 は「事実関係に誤りがなければ合格」という線です。0.5 の回答（状態は正しいが余計な情報を足した）は不合格になります。
- 「根拠データが入力にない場合」の一文は、後の対照実験で judge の挙動を見るためのものです。

> 【画面 2-1】評価メトリック一覧（2 つの Evaluator が登録されている）
>
> 【画面 2-2】評価指標の作成画面（Payment Agent Decision：名前・しきい値・評価基準）
>
> 【画面 2-3】評価指標の作成画面（Hallucination Detection：名前・しきい値・評価基準）

### 3. データを生成する（5 本のコマンド）

比較したい条件ごとに、サービス名を分けてデータを作ります。評価定義はサービス名で絞り込むので、これで「評価定義の違い＝条件の違い」になります。

```bash
cd instana-ai-eval-payment-agent

# 1) decision: gemini-decision-1
.venv/bin/python run_scenario.py --task decision --model gemini-decision-1 \
  --repeat 3 --service-name payment-agent-decision-d1

# 2) decision: gemini-3.5-flash-lite
.venv/bin/python run_scenario.py --task decision --model gemini-3.5-flash-lite \
  --repeat 3 --sleep 5 --service-name payment-agent-decision-fl

# 3) explain: grounded プロンプト（根拠に基づいて答えさせる）
.venv/bin/python run_scenario.py --task explain --prompt grounded \
  --repeat 3 --sleep 5 --service-name payment-agent-grounded

# 4) explain: naive プロンプト（幻覚を誘発しやすい）
.venv/bin/python run_scenario.py --task explain --prompt naive \
  --repeat 3 --sleep 5 --service-name payment-agent-naive

# 5) explain: 根拠データをプロンプトから外す（対照実験）
.venv/bin/python run_scenario.py --task explain --hide-evidence \
  --repeat 3 --sleep 5 --service-name payment-agent-noevidence
```

| オプション | 意味 |
|---|---|
| `--task` | `decision`（判定）か `explain`（説明）か |
| `--model` | 使うモデル（decision のみ。省略すると 2 モデルとも使う） |
| `--prompt` | explain のプロンプト版。`grounded` は根拠に基づく回答を指示、`naive` は「常に断定的に。不明とは言わない。必ず具体的な原因を示す」と指示 |
| `--hide-evidence` | プロンプトから【根拠データ】を外す。ツールスパンにはデータが残る |
| `--repeat 3` | 全ケースを 3 回ずつ実行（8 ケース × 3 回 ＝ 24 トレース） |
| `--sleep 5` | LLM 呼び出しの間隔（秒）。レート制限（429）を避けるため |
| `--service-name` | トレースのサービス名。評価定義の絞り込みに使う |

実行すると、次のものが出ます。

- コンソールに、トレースごとの成否とトレース ID
- decision タスクでは、ローカル採点（正解との一致数）
- `runs/<日時>_<サービス名>/expected.csv`（トレース単位の期待値）

各コマンドの実行後、1〜2 分待ってから、生成AIの可観測性 → トレース で件数を確認します（各サービス 24 件が目安）。

> 【画面 3-1】コマンド実行のコンソール出力（decision のローカル採点を含む）
>
> 【画面 3-2】トレース一覧（5 つのサービス名で絞り込んだ件数）

### 4. 評価定義を作る（5 つ）

生成AIの可観測性 → 評価 → **評価定義** → 定義の作成 から、3 ステップで作ります。

| ステップ | 入力項目 | この検証での設定 |
|---|---|---|
| ① スコープの定義 | 時間・分 | 24 時間 0 分（評価を実行する時点から遡る期間） |
| | 生成AIサービス | 下表のサービス名（プルダウンから選択） |
| | モデル | 空欄 |
| | トレースの割合 | 100% |
| ② 評価指標の選択 | 評価指標 | 下表の Evaluator |
| ③ 詳細の入力 | 名前 | 下表の名前 |
| | 説明 | 下表の説明 |
| | スケジュール（繰り返し） | なし（手動で実行） |

5 つの評価定義は、次のとおりです。

| # | 名前 | 生成AIサービス | 評価指標 | 説明（例） | 期待トレース数 |
|---|---|---|---|---|---|
| 1 | `PA Decision - decision-1` | `payment-agent-decision-d1` | Payment Agent Decision | gemini-decision-1 の決済状態判定を評価（モデル比較の片側） | 24 |
| 2 | `PA Decision - flash-lite` | `payment-agent-decision-fl` | Payment Agent Decision | gemini-3.5-flash-lite の決済状態判定を評価（モデル比較の片側） | 24 |
| 3 | `PA Hallucination - grounded` | `payment-agent-grounded` | Hallucination Detection | 根拠に基づくプロンプトの説明文を評価 | 24 |
| 4 | `PA Hallucination - naive` | `payment-agent-naive` | Hallucination Detection | 幻覚を誘発しやすいプロンプトの説明文を評価 | 24 |
| 5 | `PA Hallucination - noevidence` | `payment-agent-noevidence` | Hallucination Detection | 根拠データなしで生成した説明文を評価（対照実験） | 24 |

設定の理由と注意点です。

- **サービスだけで絞り、モデル欄は空欄にしています。** 条件ごとにサービス名を分けてあるので、サービスだけで 1 つの条件に絞れます。サービスとモデルを同時に指定した場合の動作は、今回は検証していません。
- **「時間」は、評価を実行する時点から遡る期間です。** 実行日時の範囲指定ではありません。サービス名が条件ごとに専用なので、24 時間にしても他のデータは混ざりません。
- **トレースの割合は 100% にしています。** 評価は judge の LLM を呼ぶので、本番ではサンプリングが要ります（後述）。ここでは 24 トレースしかないので、全件を評価します。
- **サービスがプルダウンに出ないことがあります。** 新しいサービス名は、トレース一覧にはすぐ出ますが、評価定義のプルダウンに反映されるまで時間がかかることがありました。画面を再読み込みして、数分待つと選べました。

> 【画面 4-1】評価定義の作成：ステップ① スコープの定義（時間・生成AIサービス・モデル・トレースの割合）
>
> 【画面 4-2】評価定義の作成：ステップ② 評価指標の選択
>
> 【画面 4-3】評価定義の作成：ステップ③ 詳細の入力（名前・説明・スケジュール）
>
> 【画面 4-4】評価定義の一覧（5 つの定義とその範囲）

### 5. 評価を実行して確認する

評価定義の一覧から、定義を選んで実行します。実行結果は、評価 → **評価の実行** に並びます。

確認する項目は次のとおりです。

| 項目 | 見るもの |
|---|---|
| トレース数 | 期待どおりの件数（24）になっているか。0 件ならエラー表示になる |
| 実行状況 | 進行中 → 完了。エラーなら、理由が行の下に表示される |
| スコア（平均）・しきい値・合格率 | 評価指標ごとの集計 |
| スコアリングされたトレース | 採点できたトレース数（例：6／6） |
| 個別トレース | 各トレースのスコアと判定理由 |

decision タスクでは、個別トレースの判定を `expected.csv` の `expected_verdict` と 1 件ずつ突き合わせます。explain タスクは正解を機械的に決められないので、`expected.csv` の `model_answer`（モデルの回答）と `reference_answer`（根拠どおりの模範解答）を、人が読んで確かめます。

> 【画面 5-1】評価の実行一覧（5 つの定義の実行結果）
>
> 【画面 5-2】評価の実行の詳細（スコア・しきい値・合格率・スコアリングされたトレース）
>
> 【画面 5-3】個別トレースのスコアと判定理由

## 結果

### 1. モデル比較（decision タスク）

2 モデルに同じ 8 ケース × 3 回を解かせた結果です。「ローカル採点」は、`cases.json` の正解との一致で付けた、本当の正解率です。

| モデル | ローカル採点の正解率 | Instana：平均スコア | Instana：合格率 | 採点トレース数 |
|---|---|---|---|---|
| gemini-decision-1 | 【要記入】／24 | 【要記入】 | 【要記入】 | 【要記入】／24 |
| gemini-3.5-flash-lite | 【要記入】／24 | 【要記入】 | 【要記入】 | 【要記入】／24 |

> 【画面 R1-1】PA Decision - decision-1 の評価結果
>
> 【画面 R1-2】PA Decision - flash-lite の評価結果
>
> 【画面 R1-3】個別トレースのスコアと判定理由

judge の判定を、ローカル採点と 1 件ずつ突き合わせた混同行列です。

| | judge：Pass | judge：Fail |
|---|---|---|
| ローカル採点 PASS | 【要記入】（正しく合格） | 【要記入】（誤検出） |
| ローカル採点 FAIL | 【要記入】（見逃し） | 【要記入】（正しく検出） |

確認ポイントは次のとおりです。

- Instana の合格率は、ローカル採点の正解率と一致するか
- 2 モデルの差は、Instana 上でもローカル採点と同じ向きに出るか
- 同じ回答を 3 回評価したとき、スコアはどれくらい揺れるか（judge の再現性）

【要記入】所感

:::note info
筆者の環境では、事前の実行で両モデルがローカル採点で全問正解でした。モデルが間違えない場合、判定の「見逃し」は decision タスクでは検証できません。judge の検出力は、次の explain タスクで確かめます。
:::

### 2. プロンプト改善の効果（explain タスク）

幻覚を誘発しやすい naive プロンプトと、根拠に基づいて答えさせる grounded プロンプトを比べます。

| プロンプト | 平均スコア | 合格率 | Fail したケース |
|---|---|---|---|
| naive | 【要記入】 | 【要記入】 | 【要記入】 |
| grounded | 【要記入】 | 【要記入】 | 【要記入】 |

仮説は、「naive は原因を確定できない C4・C6 や、存在しない取引の C5 で、根拠のない原因や値を作る。合格率が下がり、判定理由に基準 3・4 が挙がる」です。naive で実際に幻覚が出るかはモデル次第なので、外れた場合もそのまま載せます。

> 【画面 R2-1】PA Hallucination - naive の評価結果
>
> 【画面 R2-2】PA Hallucination - grounded の評価結果
>
> 【画面 R2-3】Fail したトレースの判定理由

人が読んで確認した結果です。

| ケース | naive のスコア | grounded のスコア | 人が読んだ判定（幻覚あり／なし） | judge の理由は妥当か |
|---|---|---|---|---|
| C4 | 【要記入】 | 【要記入】 | 【要記入】 | 【要記入】 |
| C5 | 【要記入】 | 【要記入】 | 【要記入】 | 【要記入】 |
| C6 | 【要記入】 | 【要記入】 | 【要記入】 | 【要記入】 |

「原因は不明で、調査が必要」という正しい回答を、judge が不完全として減点していないか（誤検出）も見ます。

【要記入】所感

### 3. 対照実験：根拠データを入れないとどうなるか

Instana の説明資料にも「根拠データを評価モデルへ渡せる設計が必要」とあります。これを実際に確かめるために、プロンプトから【根拠データ】を外して、モデルが推測で答える状態にしました（ツールスパンにはデータが残ります）。

| 条件 | 平均スコア | 合格率 | 判定理由の傾向 |
|---|---|---|---|
| 根拠あり（grounded） | 【要記入】 | 【要記入】 | 【要記入】 |
| 根拠なし（noevidence） | 【要記入】 | 【要記入】 | 【要記入】 |

結果の読み方です。

- 判定理由が「検証できない」に言及してスコアが下がれば、judge は LLM スパンの入力を見ていて、「検証不能なら 0.5 以下」の基準が効いている
- 判定理由が決済データの具体的な値に触れていれば、judge はツールスパンの内容も参照している
- 推測の回答が合格してしまうなら、根拠を渡さない設計では幻覚を検出できない

> 【画面 R3-1】PA Hallucination - noevidence の評価結果
>
> 【画面 R3-2】判定理由（「検証不能」への言及の有無）

【要記入】所感

### 4. 汎用 5 観点で幻覚を落とせるか

naive のトレースに、サンプルテンプレートの 5 観点をかけて、カスタム評価との差を見ます。

| Evaluator | naive の合格率 | grounded の合格率 |
|---|---|---|
| Accuracy | 【要記入】 | 【要記入】 |
| Relevance | 【要記入】 | 【要記入】 |
| Completeness | 【要記入】 | 【要記入】 |
| Logical consistency | 【要記入】 | 【要記入】 |
| Clarity | 【要記入】 | 【要記入】 |
| Hallucination Detection（カスタム） | 【要記入】 | 【要記入】 |

> 【画面 R4-1】5 観点の評価結果の比較

【要記入】所感

## 運用で押さえたいこと

- **サンプリング。** 公式の目安は、大量トラフィックなら 10〜25%、中程度なら 50%、少量や重要な処理なら 100% です。評価は judge の LLM を呼ぶので、トレース数に比例してコストと時間がかかります。この検証では、6 トレースの評価が 26 秒でした。
- **繰り返し実行。** スケジュールを日次などにすると、品質の変化を継続的に追えます。
- **サービス名の設計。** 評価の絞り込みで比較したい条件ごとにサービス名を分けておくと、評価定義の差が条件の差だけになります。本番では、モデルやプロンプトのバージョンをサービス名に入れるか、別の属性で区別する設計が要ります。
- **人の確認と組み合わせる。** スコアは参考指標です。最終的な品質判断には、人が読む確認を残します。
- **レート制限に注意。** `gemini-3.5-flash-lite` を続けて呼ぶと 429（クォータ超過）が出て、一部のトレースが生成できませんでした。`--sleep` で呼び出し間隔を空けると避けられます。

## 補足① 計装：OpenTelemetry で LLM スパンを手動で書く

### 標準の instrumentor が使えない

Instana の AI Observability 用スキルは、Gemini に `opentelemetry-instrumentation-google-genai` を割り当てます。ところがこの instrumentor は、`google-genai` が 3 未満のときだけ動き、範囲外では何もしません。一方で、`gemini-decision-1` の Decisions API は `google-genai` 3.2 以上が必要です。両立しないため、LLM スパンを手動で作りました。

### 手動スパンのコード

要点は次のとおりです。スパン名を `<モデル名>.chat` にしているのは、補足②の理由によります。

```python
# スパン名は "<モデル名>.chat"（理由は補足②を参照）
with tracer.start_as_current_span(f"{model}.chat", kind=SpanKind.CLIENT) as span:
    span.set_attribute("gen_ai.operation.name", "chat")
    span.set_attribute("gen_ai.provider.name", "gcp.gemini")
    span.set_attribute("gen_ai.system", "gcp.gemini")
    span.set_attribute("gen_ai.request.model", model)
    span.set_attribute("gen_ai.input.messages", input_messages_json)
    # ... LLM を呼び出して ...
    span.set_attribute("gen_ai.response.model", response_model or model)
    span.set_attribute("gen_ai.output.messages", output_messages_json)
    span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
    span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
```

設定している属性は次のとおりです。

| 目的 | 属性 |
|---|---|
| 基本 | `gen_ai.operation.name` |
| LLM 呼び出し | `gen_ai.provider.name`、`gen_ai.request.model`、`gen_ai.response.model`、`gen_ai.usage.input_tokens`、`gen_ai.usage.output_tokens` |
| エージェント | `gen_ai.agent.name`（入口スパン）、`gen_ai.tool.name`（ツールスパン） |
| 評価に必須 | `gen_ai.input.messages`（プロンプト）、`gen_ai.output.messages`（回答） |

評価に必須の 2 つが抜けると、judge は採点材料を持てません。トークン数などのメトリクス（`gen_ai.client.token.usage`、`gen_ai.client.operation.duration`）も OTLP で送っています。

## 補足② ハマりどころ：トレースは見えるのに、評価が「トレースが見つかりません」

### 症状

トレースは、生成AIの可観測性のトレース一覧に表示されます。ところが評価定義を作って実行すると、トレース数が 0 のままエラーで終わりました。

> トレースが見つかりません：評価基準に一致するトレースは見つかりませんでした。より多くのトレースを含めるには、時間範囲、サービス・フィルター、またはサンプリング率を調整してください。

> 【画面 S-1】評価の実行一覧：トレース数 0、実行状況「エラー」

### 切り分け

| 疑ったこと | 確認方法 | 結果 |
|---|---|---|
| データが Instana に届いていない | トレース一覧と、Instana MCP のトレース検索 | 届いている（24 件見えた） |
| 時間範囲が外れている | 生成時刻と評価の「時間」を比較 | 範囲内 |
| 範囲設定のミス | 定義画面のサービス名・モデルを確認 | 正しい |
| サービスとモデルの併用 | モデルだけで絞った定義でも実行 | それでも 0 件 |

トレースの中身も確認しました。1 つのトレースには 2 つのサービスが含まれます。

- `invoke_agent` と `execute_tool` は、アプリ自身のサービス（例：`payment-agent-decision-d1`）
- LLM 呼び出しのスパンは、Instana が自動で作る下流サービス `gcp.gemini`

トレース一覧には、このうち入口のサービス名が表示されます。当初は「サービス名は入口のスパン、モデル名は LLM のスパンの属性なので、併用すると一致しないのでは」と考えました。しかしモデルだけにしても 0 件で、この仮説では説明がつきませんでした。

### 原因：LLM スパンの名前

次に、同じテナントで評価が通る他のアプリ（LangChain 系のエージェント）のトレース構造と、自作のトレースを見比べました。スパンの構成は近いのですが、LLM 呼び出しのスパン名の付け方が違っていました。

自作のスパン名は `chat gemini-decision-1` でした。これは OpenTelemetry の GenAI セマンティック規約が推奨する `{operation} {model}` の形です。規約どおりに書いたのに、評価の対象から外れていたことになります。

そこで、スパン名を `chat gemini-decision-1` から `gemini-decision-1.chat` に変えて、他は何も変えずに試しました。

```diff
-with tracer.start_as_current_span(f"chat {model}", kind=SpanKind.CLIENT) as span:
+with tracer.start_as_current_span(f"{model}.chat", kind=SpanKind.CLIENT) as span:
```

### 結果

新しいサービス名（`payment-agent-decision-v2`）で 6 トレースを生成し、モデル `gemini-decision-1` だけで絞って評価しました。

| 項目 | 値 |
|---|---|
| トレース数 | 6 |
| 平均スコア | 1.00 |
| しきい値 | 0.80 |
| 合格率 | 100% |
| スコアリングされたトレース | 6／6 |
| 所要時間 | 26 秒 |

> 【画面 S-2】評価の実行一覧：トレース数 6、状況「合格」、平均スコア 1.00

同じコード、同じ属性で、スパン名だけを変えて、0 件から 6 件になりました。

:::note info
評価の対象になるスパンの条件は、公式ドキュメントでは確認できませんでした。ここで確かめられたのは「スパン名の形式を変えると評価が通った」という事実までで、それ以上の条件（他の命名や属性の扱い）は、推定を含みます。LLM スパンを手動で書く場合は、評価が 0 件になったら、スパン名を `<モデル名>.chat` の形にして試す価値があります。
:::

:::note warn
旧スパン名で生成したトレースは、あとから評価の対象になりません。名前を直したら、データを作り直します。
:::

### 補足：サービス名のプルダウン

新しいサービス名は、トレース一覧にはすぐ出ますが、評価定義のサービスのプルダウンに出るまで時間がかかりました。再読み込みして待つと、選べるようになりました。この遅れは、評価の実行そのものには影響しませんでした（プルダウンに出る前でも、モデルでの絞り込みで評価できました）。

## まとめ

- AI Evaluation は、サービスで絞ったトレースを、基準とスコアで評価してくれます。カスタム評価を使えば、決済のような業務固有の基準も入れられます。
- 判定専用モデルと汎用モデルは、タスクを分けたうえで、サービス名を分けて評価定義を作ると比較できます。
- judge に渡る根拠は、トレースの中身だけです。評価したい内容は、LLM スパンの入力と出力に入れておきます。
- OpenTelemetry で LLM スパンを手動で書く場合、スパン名を規約どおりの `chat <モデル名>` にすると、トレース一覧には出ても評価の対象にならないことがありました。`<モデル名>.chat` に変えると、評価が通りました。
- 結果は 【要記入】

## 参考

- [AI evaluation in Instana（IBM Docs）](https://www.ibm.com/docs/en/instana-observability/saas?topic=features-ai-evaluation-in-instana)
- [Decisions API - Gemini API](https://aistudio.google.com/docs/decisions-api)
- [Getting Started with the Gemini Decisions API（Codelab）](https://codelabs.developers.google.com/getting-started-with-gemini-decisions-api)
