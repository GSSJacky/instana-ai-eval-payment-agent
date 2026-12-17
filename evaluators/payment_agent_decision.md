# カスタムEvaluator：Payment Agent Decision

決済状態の**判定**（`--task decision` のトレース）を評価します。Instana の **生成AIの可観測性 → 評価 → 評価メトリック → 評価指標の作成** に入力します。

| 項目 | 値 |
|---|---|
| 名前 | `Payment Agent Decision` |
| しきい値 | `0.8` |
| 評価基準 | 下のブロックをそのまま貼り付け |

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

## 設計メモ

- スライドの実行結果にある「Payment Agent Decision」（しきい値 0.30）とは別に、本検証用に定義した基準です。
- この Evaluator は正解が一意に決まるため、アプリ側でも同じ基準でローカル採点し、`expected.csv` の `expected_verdict` に PASS／FAIL を出力しています。judge の判定と1件ずつ突き合わせられます。
- `gemini-decision-1` の yes/no 回答は確率（0.01〜0.99）で返るので、アプリ側で 0.5 以上を true に変換しています。
