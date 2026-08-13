# APIM AI Gateway トレース取得手順

APIM のポリシー実行をステップごとに追跡し、どのポリシーで例外（HTTP 500 など）が発生しているかを特定するための手順。

参考: [API のデバッグ / トレース（API Inspector）](https://learn.microsoft.com/ja-jp/azure/api-management/api-management-howto-api-inspector)

## 全体像

トレースは 3 ステップ。**管理プレーン（az CLI）とデータプレーン（ゲートウェイ）を行き来する**のがポイント。

```mermaid
flowchart LR
    A["① デバッグトークン発行<br/>listDebugCredentials<br/>(管理プレーン / az CLI)"] --> B["② ゲートウェイへリクエスト<br/>Apim-Debug-Authorization ヘッダー付き<br/>→ 応答の Apim-Trace-Id を取得<br/>(データプレーン / VM)"]
    B --> C["③ トレース本文を取得<br/>listTrace<br/>(管理プレーン / az CLI)"]
```

> **Internal VNet の注意**: 本環境の APIM は `virtualNetworkType=Internal`。ゲートウェイ（②）は VNet 内からしか到達できないため、②だけは VNet 内の VM（bash）で実行する。①③は管理プレーンなのでどこからでも可。

## 環境情報

| 項目 | 値 |
| --- | --- |
| Subscription | `f579f912-2b09-445e-ad13-7b003927ad3e` |
| Resource Group | `20260804-fdry-apim` |
| APIM サービス | `apim-fdry-test` |
| ゲートウェイホスト | `apim-fdry-test.azure-api.net` |
| 対象 API（完全修飾 apiId） | `/subscriptions/f579f912-2b09-445e-ad13-7b003927ad3e/resourceGroups/20260804-fdry-apim/providers/Microsoft.ApiManagement/service/apim-fdry-test/apis/fdry` |
| API path | `v1` |
| サブスクリプションキーヘッダー | `api-key` |
| api-version | `2024-05-01`（トレース系 REST）/ `2024-10-21`（チャット補完） |

---

## ① デバッグトークンを発行（az CLI）

REST API `listDebugCredentials` を実行する。

> **注意**: `apiId` は**完全修飾 ID** が必須。`/apis/fdry` だけだと 400 `LinkedInvalidPropertyId` になる。

bash はシングルクォートで JSON をそのまま渡せるため、ファイルなしで一行実行できる。発行トークンをそのまま `$DBG` に格納する:

```bash
DBG=$(az rest --method post --url "https://management.azure.com/subscriptions/f579f912-2b09-445e-ad13-7b003927ad3e/resourceGroups/20260804-fdry-apim/providers/Microsoft.ApiManagement/service/apim-fdry-test/gateways/managed/listDebugCredentials?api-version=2024-05-01" --headers "Content-Type=application/json" --body '{"credentialsExpireAfter":"PT1H","apiId":"/subscriptions/f579f912-2b09-445e-ad13-7b003927ad3e/resourceGroups/20260804-fdry-apim/providers/Microsoft.ApiManagement/service/apim-fdry-test/apis/fdry","purposes":["tracing"]}' --query token -o tsv)
```

この `$DBG` を②の `Apim-Debug-Authorization` ヘッダーにそのまま使える（同じ VM 内 bash で①→②を連続実行できる）。

出力例（このトークンを②で使う。`ex` が失効時刻 UTC）:

```
aid=fdry&iss=...&p=tracing&ex=20260804064305&sn=...
```

## ② ゲートウェイへリクエスト（VM 内 bash）

発行トークンを `Apim-Debug-Authorization` ヘッダーに付けて、通常のチャット補完を叩く。応答ヘッダーに `Apim-Trace-Id` が返る（`-i` でヘッダー表示）。

> **注意**:
> - `$APIM_URL` に `https://` を**含めない**（二重スキーム防止）。
> - トークンは**シングルクォート**で囲む（`&` や `%` をシェルに解釈させない）。

```bash
curl -i -X POST "https://$APIM_URL/v1/openai/deployments/gpt-5-mini/chat/completions?api-version=2024-10-21" -H "Content-Type: application/json" -H "api-key: $SUBSCRIPTION_KEY" -H "Apim-Debug-Authorization: $DBG" -d '{"messages":[{"role":"user","content":"こんにちは"}]}'
```

応答ヘッダーから値を控える:

```
Apim-Trace-Id: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

## ③ トレース本文を取得（az CLI）

`listTrace` に `traceId` を渡すと、`inbound` / `backend` / `outbound` の各ポリシー実行ログ（JSON）が返る。

```bash
az rest --method post --url "https://management.azure.com/subscriptions/f579f912-2b09-445e-ad13-7b003927ad3e/resourceGroups/20260804-fdry-apim/providers/Microsoft.ApiManagement/service/apim-fdry-test/gateways/managed/listTrace?api-version=2024-05-01" --headers "Content-Type=application/json" --body '{"traceId":"<Apim-Trace-Id の値>"}'
```

ログの中で例外が出ているポリシー行を探す。今回の 500 では `authentication-managed-identity` の行に次のメッセージが出ていた:

```
Managed service identity with client ID 'systemAssigned' is not enabled for this service
and authentication-managed-identity policy cannot be used.
```

参考: [authentication-managed-identity ポリシー](https://learn.microsoft.com/ja-jp/azure/api-management/authentication-managed-identity-policy) / [APIM でのマネージド ID の使用](https://learn.microsoft.com/ja-jp/azure/api-management/api-management-howto-use-managed-service-identity)

---

## トラブルシューティングのヒント

- APIM の汎用 500（`statusCode` / `message` / `activityId` だけの応答）＝**ポリシー内で例外**が起きているサイン。トレースで発生ポリシーを特定する。
- トークンは失効時刻（`ex`）を過ぎたら①からやり直す。
- `listDebugCredentials` / `listTrace` の `apiId` は必ず完全修飾 ID を使う。
- マネージド ID を `None` に切り替えて戻すのは NG（新しい principalId が生成され RBAC が壊れる）。
