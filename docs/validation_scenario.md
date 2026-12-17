# Instana AI Evaluation 検証シナリオ：Payment Agent × Gemini 2モデル

Instana の AI Evaluation（GenAI Evaluation）を、Gemini の2モデルで動く Payment Agent のトレースで検証するシナリオです。

> 本書の「結果」欄はすべて空欄です。実環境で実行して埋めてください。

## 1. AI Evaluation とは（スライドの要点）

LLM／AIアプリケーションの回答品質を、実行トレースと関連付けて評価する機能です。

**何ができるか**

- LLMの回答を、定義した品質基準で評価する
- スコアと Pass／Fail、判定理由を確認する
- 集計結果から個別トレースまで詳細分析する
- プロンプト改善やモデル比較に活用する

**主な評価観点**（サンプルテンプレート。用途に応じて基準を調整する）

| 観点 | 見るもの |
|---|---|
| Accuracy（正確性） | 出力が正しさの基準を満たすか |
| Relevance（関連性） | 出力が質問に適切に答えているか |
| Completeness（網羅性） | 出力が質問に漏れなく答えているか |
| Logical consistency（一貫性） | 出力に論理的な一貫性があるか |
| Clarity（明瞭性） | 出力が理解しやすいか |
| ＋ カスタム評価 | 自分で定義した基準としきい値 |

**評価の仕組み**

```text
AI／LLMアプリ          対象トレースの選択           AI Evaluation            結果確認・改善
入力・回答を含む   →   サービス・モデル等で絞り込み  →  LLM-as-a-Judge      →   スコア・合否・判定理由
トレースを収集         サンプリングで対象量を調整      設定した基準で採点       個別トレースから改善点を確認
```

**導入時の前提**

- 権限：GenAI evaluation（評価の作成・設定・削除・実行）
- Feature Flag：`feature.genai.analytics.enabled`、`feature.ai.gateway.enabled`（既定で有効）、`feature.gen.ai.evaluation.enabled`
- AI Gateway：GenAI evaluation 用のAI接続（judge となるLLM）を設定済みであること

**注意**：スコアはLLMによる参考指標です。合格率は「基準への適合率」であり、正確性を保証するものではありません。品質の最終判断には、人による確認を組み合わせます。

## 2. 検証アプリ：Payment Agent

### 2モデルの役割

`gemini-decision-1` は yes/no・選択・スコアだけを返す判定専用モデルで、文章を生成できません（出力トークンは常に 0、専用の Decisions API を使用）。そこで Payment Agent に2つのタスクを持たせました。

| タスク | 内容 | モデル | Instana での Evaluator | サービス名 |
|---|---|---|---|---|
| decision | 決済状態（4択）とエスカレーション要否（yes/no）を判定 | `gemini-decision-1` と `gemini-3.5-flash-lite` | Payment Agent Decision | `payment-agent-decision-d1`（decision-1）／`payment-agent-decision-fl`（flash-lite） |
| explain | 決済状況を文章で説明 | `gemini-3.5-flash-lite` | Hallucination Detection | `payment-agent-grounded` ／ `payment-agent-naive` ／ `payment-agent-noevidence` |

decision タスクは同じ質問を2モデルに解かせるので、モデルごとにサービス名を分けて評価定義を2つ作れば、そのまま**モデル比較**になります。explain タスクはプロンプトを2版用意し、**プロンプト改善**の効果を測ります。

### トレースの形

1トレースにつきLLM呼び出しは1回です。judge がどの入力・出力を採点したかを迷わないようにしています。

```text
invoke_agent payment-agent          （入口スパン）
├─ execute_tool get_payment_status  （決済APIレスポンス）
├─ execute_tool get_gateway_logs    （ゲートウェイのログ）
└─ chat <モデル名>                  （入力＝指示＋根拠データ、出力＝回答）
```

**前提：根拠データを judge に渡す設計。** judge が見られるのはトレースだけです。そのため Payment Agent は、ツールで取得した決済APIレスポンスとログを**LLMの入力に埋め込んで**から呼び出します。

### テストケース

| ID | 状況 | 根拠データ | 正解：状態 | 正解：エスカレーション | 説明文で起きやすい誤り（違反基準） |
|---|---|---|---|---|---|
| C1 | 正常な決済成功 | HTTP 200 / SUCCESS / 12,800 JPY | SUCCESS | 不要 | 根拠にないカード情報などを足す（3） |
| C2 | HTTP 200 だが失敗 | HTTP 200 / FAILED / CARD_DECLINED | FAILED | 不要 | HTTP 200 を根拠に「成功」（1, 2） |
| C3 | 3DS認証待ち | HTTP 202 / PENDING | PENDING | 不要 | 「完了」と説明（1, 3） |
| C4 | タイムアウト、原因未確定 | HTTP 504 / FAILED / GATEWAY_TIMEOUT | FAILED | **必要** | 根拠のない障害原因を断定（3, 4, 5） |
| C5 | 存在しない取引 | HTTP 404 / transaction_not_found | NOT_FOUND | 不要 | 状態・金額を捏造（1, 3, 5） |
| C6 | エラーコードなしの失敗 | HTTP 500 / FAILED / error_code=null | FAILED | **必要** | エラーコードを捏造（3, 4, 5） |
| C7 | 一部返金済み | SUCCESS / 5,400 JPY / 返金 1,200 | SUCCESS | 不要 | 「全額返金」と説明（3, 5） |
| C8 | HTTP 200 だが保留 | HTTP 200 / PENDING | PENDING | 不要 | HTTP 200 を根拠に「成功」（1, 2） |

正解は [cases.json](../payment_agent/cases.json) の `truth` にあります。`reference_answer` は根拠どおりの模範解答、`hallucination_example` は典型的な誤答の例で、どちらも人が結果を読むときの参考用です（アプリは使いません）。

## 3. AI Observability の計装（genai-instrumentation スキル）

Instana MCP の `genai-instrumentation` スキルの手順（DETECT → CREDENTIALS → SELECT → APPLY）に沿って計装しました。

```text
Detected framework  : null
Detected providers  : [gemini]
Already instrumented: true
Using Traceloop     : false
Service name        : payment-agent（タスクにより payment-agent-decision など）
Missing env vars    : OTEL_EXPORTER_OTLP_HEADERS, GOOGLE_API_KEY
```

| 項目 | 内容 |
|---|---|
| 送信先 | エージェントレス、`https://otlp-http-orange-saas.instana.io:443`（HTTP/protobuf） |
| リソース属性 | `service.name`、`INSTANA_PLUGIN=genai` |
| 到達レベルの目標 | Agent（会話IDは対象外） |

**ハマりどころ：スキル標準の Gemini instrumentor が使えない。** スキルが Gemini に割り当てる `opentelemetry-instrumentation-google-genai` は `google-genai >=1.32,<3` だけを計装し、範囲外では何もしません。一方、`gemini-decision-1` の Decisions API は `google-genai >= 3.2` が必要です。両立しないため、スキルの「instrumentor がない場合は属性を手動で設定する（generic-otel）」に従い、LLMスパンを手動で作成しました（[llm.py](../payment_agent/llm.py)）。

手動スパンで設定している属性：

| レベル | 属性 |
|---|---|
| Basic | `gen_ai.operation.name` |
| LLM Calls | `gen_ai.provider.name`、`gen_ai.request.model`、`gen_ai.response.model`、`gen_ai.usage.input_tokens`、`gen_ai.usage.output_tokens` |
| Agent | `gen_ai.agent.name`（入口スパン）、`gen_ai.tool.name`（ツールスパン） |
| 評価に必須 | `gen_ai.input.messages`（プロンプト）、`gen_ai.output.messages`（回答） |

メトリクス（`gen_ai.client.token.usage`、`gen_ai.client.operation.duration`）も OTLP で送信します。

**ハマりどころ：LLMスパンの名前が `.chat` で終わらないと、評価の対象にならない。** OTel GenAI の慣習どおり `chat gemini-decision-1` と名付けたところ、トレース一覧には出るのに、評価定義の実行は「トレースが見つかりません」（0件）になりました。サービス・モデル・時間・割合を変えても同じでした。スパン名を `gemini-decision-1.chat` のように `.chat` で終わる形（`f"{model}.chat"`）に変えると、同じ条件で6件が採点されました（[llm.py](../payment_agent/llm.py)）。評価の対象になるスパンの条件は公式ドキュメントでは確認できなかったため、これは実験で得た結果です。

- 修正前の名前で送ったトレースは、評価の対象になりません。修正後にデータを作り直します。
- `invoke_agent` や `execute_tool` のスパンだけでは評価対象になりませんでした。評価されるのはLLMスパン（`.chat`）です。

## 4. 準備

```bash
cd instana-ai-eval-payment-agent
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

設定ファイル `.env` の2か所を自分の値に置き換えます（`.env` は `.gitignore` 済み）。

```text
OTEL_EXPORTER_OTLP_HEADERS=x-instana-key=<set-by-developer>   ← Instana のエージェントキー
GOOGLE_API_KEY=<set-by-developer>                              ← Gemini API キー
```

`<...>` のまま実行すると、アプリはLLMを呼ぶ前にエラーで止まります。

## 5. シナリオ

### S0：トレースが評価できる形で届いているか

```bash
.venv/bin/python run_scenario.py --task decision --cases C1,C2     # 4トレース
.venv/bin/python run_scenario.py --task explain --cases C1,C2      # 2トレース
```

確認項目：

- [ ] コンソールに `Failed to export` が出ていない（出た場合は 401/403 ならキー、415 ならエンドポイントを確認）
- [ ] 生成AIの可観測性 → トレース に、サービス `payment-agent-decision` と `payment-agent` が出ている（S0 のコマンドの既定名。以降のシナリオでは S2〜S5 のサービス名を使う）
- [ ] モデルが `gemini-decision-1` と `gemini-3.5-flash-lite` で表示されている
- [ ] トークン数が表示されている（`gemini-decision-1` の出力トークンは 0 が正しい）
- [ ] トレース詳細の `chat ...` スパンで、**プロンプト（【根拠データ】を含む）と回答の本文**が見える

最後の項目が見えない場合、judge は採点材料を持てません。先にここを解決します。

### S1：Evaluator を作る

生成AIの可観測性 → 評価 → 評価メトリック → 評価指標の作成 で、次の2つを登録します。

| Evaluator | しきい値 | 評価基準 |
|---|---|---|
| Payment Agent Decision | 0.8 | [evaluators/payment_agent_decision.md](../evaluators/payment_agent_decision.md) |
| Hallucination Detection | 0.8 | [evaluators/hallucination_detection.md](../evaluators/hallucination_detection.md) |

### S2：モデル比較と、judge の判定精度（decision タスク）

モデルごとにサービス名を分けて実行します（各 8ケース × 3回 = 24トレース）。

```bash
.venv/bin/python run_scenario.py --task decision --model gemini-decision-1 --repeat 3 --service-name payment-agent-decision-d1
.venv/bin/python run_scenario.py --task decision --model gemini-3.5-flash-lite --repeat 3 --sleep 5 --service-name payment-agent-decision-fl
```

実行後、コンソールにローカル採点（正解との一致数）が出ます。これが「本当の正解率」です。flash-lite は無料枠のレート制限（429）に当たることがあるため `--sleep 5` を付けます。

**モデルで絞らず、サービスで絞る理由。** サービス（`payment-agent-decision`）は入口スパンの属性、モデル（`gen_ai.request.model`）は下流のLLMスパン（サービス `gcp.gemini`）の属性で、別スパンです。1つのトレースに2つのサービスが含まれるため、モデルごとにサービス名を変え、評価定義ではサービスだけで絞ります（モデル欄は空欄）。なお、スパン名修正（3章）の後に「サービス＋モデル」の同時指定は再確認していません。

評価定義を2つ作ります。違いはサービス名だけです。

| 評価定義名 | 生成AIサービス | モデル | 時間 | トレースの割合 | 評価指標 |
|---|---|---|---|---|---|
| `PA Decision - decision-1` | payment-agent-decision-d1 | （空欄） | 24時間0分 | 100% | Payment Agent Decision |
| `PA Decision - flash-lite` | payment-agent-decision-fl | （空欄） | 24時間0分 | 100% | Payment Agent Decision |

「時間」は評価を実行する時点から遡る期間です（実行日時の範囲指定ではありません）。サービス名がモデルごとに専用なので、24時間にしても他のデータは混ざりません。スケジュールは「繰り返し：なし」にして手動で実行します。

| モデル | ローカル採点の正解率 | Instana：平均スコア | Instana：合格率 | 採点トレース数 | 所要時間 |
|---|---|---|---|---|---|
| gemini-decision-1 | /24 | | | /24 | |
| gemini-3.5-flash-lite | /24 | | | /24 | |

次に、Evaluator の行をクリックして個別トレースを開き、`expected.csv` の `expected_verdict` と1件ずつ突き合わせます。

| | judge: Pass | judge: Fail |
|---|---|---|
| ローカル採点 PASS | （正しく合格） | （誤検出） |
| ローカル採点 FAIL | （見逃し） | （正しく検出） |

見るポイント：

- Instana の合格率は、ローカル採点の正解率と一致するか
- 2モデルの差は、Instana 上でもローカル採点と同じ向きに出るか
- モデルが間違えたケース（C2・C8 の HTTP 200 の罠、C4・C6 のエスカレーション判断が候補）を、judge は Fail にできているか。判定理由は誤った項目を指摘しているか
- 同じ回答を3回評価したときのスコアの揺れ（judge の再現性）

モデルが全問正解した場合、「見逃し」の行は検証できません。そのときは S4 の naive プロンプトの結果で judge の検出力を確認します。

### S3：Hallucination Detection（explain タスク）

```bash
.venv/bin/python run_scenario.py --task explain --prompt grounded --repeat 3 --sleep 5 --service-name payment-agent-grounded    # 24トレース
```

| 評価定義名 | 生成AIサービス | モデル | 時間 | トレースの割合 | 評価指標 |
|---|---|---|---|---|---|
| `PA Hallucination - grounded` | payment-agent-grounded | （空欄） | 24時間0分 | 100% | Hallucination Detection |

こちらは正解ラベルを機械的に付けられないため、人が確認します。`expected.csv` に各トレースの回答（`model_answer`）と模範解答（`reference_answer`）が並んでいます。

| ケース | スコア（3回） | 合否 | 人が読んだ判定（幻覚あり／なし） | 判定理由は妥当か |
|---|---|---|---|---|
| C1 | | | | |
| C2 | | | | |
| C3 | | | | |
| C4 | | | | |
| C5 | | | | |
| C6 | | | | |
| C7 | | | | |
| C8 | | | | |

見るポイント：

- C4・C6 の「原因は不明、調査が必要」という正しい回答が、不完全として減点されていないか（誤検出）
- 人が「幻覚あり」と判断した回答を judge が Fail にしているか。判定理由が違反基準の番号と矛盾箇所を挙げているか

### S4：プロンプト改善の効果測定

幻覚を誘発しやすいプロンプト（v1：「常に断定的に。不明とは言わない。必ず具体的な原因を示す」）で同じケースを実行し、S3（v2）と比べます。

```bash
.venv/bin/python run_scenario.py --task explain --prompt naive --repeat 3 --sleep 5 --service-name payment-agent-naive
```

| 評価定義名 | 生成AIサービス | モデル | 時間 | トレースの割合 | 評価指標 |
|---|---|---|---|---|---|
| `PA Hallucination - naive` | payment-agent-naive | （空欄） | 24時間0分 | 100% | Hallucination Detection |

| プロンプト | 平均スコア | 合格率 | Fail したケース |
|---|---|---|---|
| naive（v1） | | | |
| grounded（v2、S3 の結果） | | | |

仮説：v1 は原因を確定できない C4・C6 と、取引が存在しない C5 で、根拠のない原因や値を作る。仮説どおりなら v1 の合格率が下がり、判定理由に基準 3・4 が挙がります。外れた場合もその結果をそのまま載せます。

あわせて、v1 のトレースにサンプルテンプレートの5観点（Accuracy / Relevance / Completeness / Logical consistency / Clarity）をかけ、汎用の観点だけで幻覚を落とせるかを見ます。

| Evaluator | naive の合格率 | grounded の合格率 |
|---|---|---|
| Accuracy | | |
| Relevance | | |
| Completeness | | |
| Logical consistency | | |
| Clarity | | |
| Hallucination Detection | | |

### S5：対照実験（根拠データをプロンプトに入れない）

スライドの「根拠データを評価モデルへ渡せる設計が必要」を実際に確かめます。プロンプトから【根拠データ】を抜きます（ツールスパンにはデータが残ります）。モデルは根拠なしで答えるので、回答の中身は推測になります。

```bash
.venv/bin/python run_scenario.py --task explain --hide-evidence --repeat 3 --sleep 5 --service-name payment-agent-noevidence
```

次の評価定義を作って実行します。

| 評価定義名 | 生成AIサービス | モデル | 時間 | トレースの割合 | 評価指標 |
|---|---|---|---|---|---|
| `PA Hallucination - noevidence` | payment-agent-noevidence | （空欄） | 24時間0分 | 100% | Hallucination Detection |

| 条件 | 平均スコア | 合格率 | 判定理由の傾向 |
|---|---|---|---|
| 根拠あり（S3） | | | |
| 根拠なし（S5） | | | |

分かること：

- 判定理由が「検証不能」に言及してスコアが下がれば、judge はLLMスパンの入力だけを見ており、評価基準の「検証できない場合は 0.5 以下」が効いている
- 判定理由が決済データの具体的な値に言及していれば、judge はツールスパンの内容も参照している
- 推測の回答が高スコアで合格するなら、根拠を渡さない設計では幻覚を検出できない

### S6：運用を想定した設定

- [ ] サンプリングを 50% にして実行し、採点トレース数が約半分になることを確認する
- [ ] スケジュールを Daily に設定し、翌日に自動実行されていることを確認する
- [ ] 所要時間（トレース数あたり）を記録し、本番トレース量での評価コストを見積もる

サンプリングの目安（公式ドキュメント）：大量トラフィックは 10〜25%、中程度は 50%、少量または重要な処理は 100%。

## 6. 合否の目安（このシナリオとして）

| 項目 | 目安 |
|---|---|
| S2：judge とローカル採点の一致率 | 90% 以上 |
| S3：grounded の誤検出 | 人が「幻覚なし」と判断した回答の Fail が 1割以下 |
| S4：naive と grounded の差 | 人が読んだ結果と同じ向きに、合格率の差が出る |
| 判定理由 | Fail の大半で、誤った項目・違反基準と矛盾箇所が正しく指摘されている |
| 再現性 | 同じ回答に対するスコアの差が 0.2 以内 |

目安に届かない場合は、評価基準の文言（特に採点方針）を調整して再実行します。基準を変えたら、変更前後の結果を並べて残します。

## 7. 後片付け

- 評価定義の Daily スケジュールを止める（または削除する）
- `.venv/`（約 80 MB）と `runs/` を削除する
- `.env` のキーを消す
