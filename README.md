# Payment Agent：Instana AI Evaluation 検証アプリ

Instana の AI Evaluation（LLM-as-a-Judge）を検証するためのサンプルです。Gemini の2モデルで動きます。

| タスク | 内容 | モデル |
|---|---|---|
| `decision` | 決済状態（4択）とエスカレーション要否（yes/no）を判定 | `gemini-decision-1`、`gemini-3.5-flash-lite` |
| `explain` | 決済状況を文章で説明 | `gemini-3.5-flash-lite` |

`gemini-decision-1` は判定専用モデルで文章を生成できないため、`explain` には使えません。

- OpenTelemetry で計装済み（`INSTANA_PLUGIN=genai`、プロンプトと回答をスパンに記録）
- 実行ごとに `expected.csv`（trace_id、正解、モデルの回答）を出力。`decision` はローカル採点の PASS／FAIL 付き

## 前提

- Python 3.10 以上
- Instana（生成AIの可観測性と AI evaluation が使えるテナント）
- Gemini API キー（`gemini-decision-1` と `gemini-3.5-flash-lite` が使えるもの）

## セットアップ

```bash
git clone https://github.com/GSSJacky/instana-ai-eval-payment-agent.git
cd instana-ai-eval-payment-agent
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env
```

`.env` を開き、次の3か所を自分の環境に合わせます（`.env` は `.gitignore` 済みで、リポジトリには含まれません）。

| 変数 | 設定する値 |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | テナントのリージョンに合う OTLP/HTTP エンドポイント（例は orange）。`/v1/traces` は付けない |
| `OTEL_EXPORTER_OTLP_HEADERS` | `x-instana-key=<エージェントキー>`。Instana UI の 生成AIの可観測性 → Get started に表示される |
| `GOOGLE_API_KEY` | Gemini API キー |

`<set-by-developer>` のまま実行すると、アプリは LLM を呼ぶ前にエラーで止まります。

## 使い方

まず少数のトレースで、Instana に届くことを確認します。

```bash
.venv/bin/python run_scenario.py --task decision --cases C1,C2
```

コンソールに `Failed to export` が出ていなければ送信できています（401/403 はキー、415 はエンドポイントを確認）。Instana UI の 生成AIの可観測性 → トレース に、サービス `payment-agent-decision` が出ます。

検証本番では、条件ごとにサービス名を分けてデータを作り、評価定義をサービスで絞ります。

```bash
.venv/bin/python run_scenario.py --task decision --model gemini-decision-1 --repeat 3 --service-name payment-agent-decision-d1
.venv/bin/python run_scenario.py --task decision --model gemini-3.5-flash-lite --repeat 3 --sleep 5 --service-name payment-agent-decision-fl
.venv/bin/python run_scenario.py --task explain --prompt grounded --repeat 3 --sleep 5 --service-name payment-agent-grounded
.venv/bin/python run_scenario.py --task explain --prompt naive --repeat 3 --sleep 5 --service-name payment-agent-naive
.venv/bin/python run_scenario.py --task explain --hide-evidence --repeat 3 --sleep 5 --service-name payment-agent-noevidence
```

次に Instana UI で、Evaluator（[evaluators/](evaluators/) の評価基準）と評価定義を作って実行します。手順と結果の記入表は [docs/validation_scenario.md](docs/validation_scenario.md) にあります。

注意：

- LLM スパンの名前は `<モデル名>.chat` にしています（[payment_agent/llm.py](payment_agent/llm.py)）。この形でないと、評価定義が「トレースが見つかりません」になりました。
- `gemini-3.5-flash-lite` は無料枠のレート制限（429）に当たることがあるため、`--sleep 5` を付けます。
- 実行のたびに `runs/<日時>_<サービス名>/expected.csv` ができます。`decision` はローカル採点の結果、`explain` は回答と模範解答を人が読むために使います。`runs/` は `.gitignore` 済みです。

## オプション

| オプション | 内容 |
|---|---|
| `--task decision\|explain` | 実行するタスク（必須） |
| `--model a,b` | モデルを指定（既定はタスクごとの上表のモデル） |
| `--prompt grounded\|naive` | `explain` のシステムプロンプト |
| `--hide-evidence` | 対照実験：根拠データをプロンプトに入れない |
| `--cases C2,C4` | ケースを絞る |
| `--repeat N` | 各ケースを N 回実行 |
| `--sleep 秒` | LLM呼び出しの間隔（既定 1 秒） |
| `--export file` | Instana に送らず、スパンを `runs/.../spans.jsonl` に書き出す |

サービス名はタスクで決まります：`payment-agent-decision`、`payment-agent`、`payment-agent-naive`、`payment-agent-noevidence`。

## ファイル

| ファイル | 内容 |
|---|---|
| [docs/validation_scenario.md](docs/validation_scenario.md) | 検証シナリオ（S0〜S6）と結果記入表 |
| [evaluators/payment_agent_decision.md](evaluators/payment_agent_decision.md) | Evaluator「Payment Agent Decision」の評価基準 |
| [evaluators/hallucination_detection.md](evaluators/hallucination_detection.md) | Evaluator「Hallucination Detection」の評価基準 |
| [payment_agent/cases.json](payment_agent/cases.json) | 8ケースの根拠データと正解 |
| [payment_agent/agent.py](payment_agent/agent.py) | エージェント本体、プロンプト、判定項目 |
| [payment_agent/llm.py](payment_agent/llm.py) | Gemini 呼び出しと GenAI スパン（手動計装） |
| [payment_agent/telemetry.py](payment_agent/telemetry.py) | OpenTelemetry 設定 |
| [run_scenario.py](run_scenario.py) | 実行スクリプト |

決済データはすべて架空です。
