# APIM AI Gateway トラブルシューティング記録

APIM（`apim-fdry-test`）を AI Gateway として Foundry（Azure AI Services）の前段に置いた構成で、チャット補完呼び出しが **HTTP 500** で失敗した事象の原因分析と解決手順の記録。最終的に **HTTP 200** で正常応答するところまで到達した。

---

## 1. 構成概要

| 要素 | 値 |
|---|---|
| APIM | `apim-fdry-test`（Developer SKU, `virtualNetworkType=Internal`）|
| VNet | `vnet-fdry-apim`（データプレーンは VNet 内からのみ到達可）|
| リソースグループ | `20260804-fdry-apim` |
| サブスクリプション | kdm-sdbx（`f579f912-2b09-445e-ad13-7b003927ad3e`）|
| APIM ホスト | `apim-fdry-test.azure-api.net` |
| API パス | `v1` |
| サブスクリプションキー ヘッダー | `api-key`（値は秘匿）|
| バックエンド | `fdry-ai-endpoint` → `https://fdry-apim-test.services.ai.azure.com/` |
| Foundry アカウント | `fdry-apim-test`（`Microsoft.CognitiveServices/accounts`, プロジェクト `proj-fdry-apim`）|
| モデル | gpt-5-mini（2025-08-07）／ Japan East |
| **重要設定** | Foundry 側 **`disableLocalAuth=true`**（APIキー認証無効・Entra トークン必須）|

テストは VNet 内の VM（`vm-fdry-apim-test`, bash）から実施。

### 認証は二層構造

| 区間 | 認証方式 | 実現方法 |
|---|---|---|
| クライアント → APIM | サブスクリプションキー | `api-key` ヘッダー |
| APIM → Foundry | **Entra Bearer トークン** | `authentication-managed-identity` ポリシー **または** バックエンドエンティティの MI 資格情報 |

クライアントの `api-key` は Foundry には渡らない（ポリシー `set-header name="api-key" exists-action="delete"` で削除）。

> APIM → Foundry のトークン付与には **2 つの経路**があり、どちらか一方でも成立すれば認証が通る（[セクション 8](#8-authentication-managed-identity-ポリシーを消しても-200-が返る理由解決済み) 参照）。

### 適用中の APIM ポリシー（`fdry` API）

```xml
<policies>
  <inbound>
    <base />
    <set-backend-service id="apim-generated-policy" backend-id="fdry-ai-endpoint" />
    <authentication-managed-identity resource="https://cognitiveservices.azure.com" />
    <set-header name="api-key" exists-action="delete" />
    <llm-token-limit tokens-per-minute="1000" counter-key="@(context.Subscription.Id)" estimate-prompt-tokens="false" />
  </inbound>
  <backend><base /></backend>
  <outbound><base /></outbound>
  <on-error><base /></on-error>
</policies>
```

---

## 2. 事象

VNet 内 VM からのチャット補完呼び出しが **HTTP 500 Internal Server Error** で失敗。クライアントには原因が見えない汎用的な 500 のみ返却される。

```bash
curl -i -X POST "https://$APIM_URL/v1/openai/deployments/gpt-5-mini/chat/completions?api-version=2024-10-21" \
  -H "Content-Type: application/json" \
  -H "api-key: <subscription-key>" \
  -d '{"messages":[{"role":"user","content":"こんにちは"}]}'
```

---

## 3. 原因

インバウンドの **`authentication-managed-identity` ポリシーがゲートウェイのランタイムで失敗**していた。

```
Managed service identity with client ID 'systemAssigned' is not enabled for this service
```

- **コントロールプレーン（ARM）上はマネージド ID が有効**と表示される
- しかし**データプレーン（ゲートウェイ）側には使用可能な MI が同期されていなかった**
- この**同期ギャップ**によりトークン取得に失敗 → バックエンドは一度も呼ばれず → アウトバウンドで汎用 500 を返却

トレース（api-inspector）で、失敗しているポリシーが `authentication-managed-identity` であることを特定できた（[APIM のデバッグ/トレース](https://learn.microsoft.com/ja-jp/azure/api-management/api-management-howto-api-inspector)）。

---

## 4. 解決手順

システム割り当てマネージド ID を**いったん無効化 → 再有効化**して、コントロールプレーンとデータプレーンを再同期させた。

```bash
# 1) MI を無効化（body: {"identity":{"type":"None"}}）
az rest --method patch \
  --url "https://management.azure.com/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.ApiManagement/service/apim-fdry-test?api-version=2024-05-01" \
  --body @apim-identity-none.json

# 2) MI を再有効化（body: {"identity":{"type":"SystemAssigned"}}）→ 新しい principalId が発行される
az rest --method patch \
  --url "https://management.azure.com/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.ApiManagement/service/apim-fdry-test?api-version=2024-05-01" \
  --body @apim-identity-sa.json

# 3) 新 principalId に Foundry アカウントスコープで RBAC を再付与
az role assignment create \
  --assignee-object-id <new-principalId> \
  --assignee-principal-type ServicePrincipal \
  --role "Cognitive Services OpenAI User" \
  --scope "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/fdry-apim-test"

az role assignment create \
  --assignee-object-id <new-principalId> \
  --assignee-principal-type ServicePrincipal \
  --role "Foundry User" \
  --scope "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/fdry-apim-test"
```

> **注意**: MI を再作成すると **principalId が新しくなる**ため、旧 principalId に付けていた RBAC は無効になる。必ず新 principalId へロールを付け直すこと。

### 効かなかった対処

- no-op の `az apim update`
- `applynetworkconfigurationupdates`
- `az apim update --set identity.type=None`（そもそも無効な指定。`az rest` の PATCH + body ファイルを使う）

---

## 5. 結果（HTTP 200）

VNet 内 VM から再テストし、正常応答を確認。

| 項目 | 値 |
|---|---|
| ステータス | 200 |
| `x-ms-served-model` | gpt-5-mini-2025-08-07 |
| `x-ms-region` | Japan East |
| total_tokens | 166 |

---

## 6. `authentication-managed-identity` ポリシーは必要か

**Entra トークン自体は必須**だが、このポリシーが唯一の手段ではない。Foundry バックエンドが **`disableLocalAuth=true`** のため API キー認証を受け付けず、**Entra Bearer トークンが必須**となる。そのトークンは以下の**いずれかが供給すれば成立**する（[セクション 8](#8-authentication-managed-identity-ポリシーを消しても-200-が返る理由解決済み) 参照）。

- インバウンドの `authentication-managed-identity` ポリシー
- バックエンドエンティティの MI 資格情報（Foundry/AI インポート時に自動構成）

今回の障害時は前者（ポリシー）を使っていたため、それがランタイムで失敗して 500 になった（[authentication-managed-identity ポリシー](https://learn.microsoft.com/ja-jp/azure/api-management/authentication-managed-identity-policy)、[Azure OpenAI の RBAC](https://learn.microsoft.com/ja-jp/azure/ai-services/openai/how-to/role-based-access-control)）。

`test` ファイルの直接呼び出し（手動で `Authorization: Bearer $TOKEN` を付与）が、まさにこの MI によるトークン付与を自動化している処理の手動版に相当する。

---

## 7. 401 と 500 の違い（切り分けの勘所）

| ケース | 拒否する主体 | ステータス | 意味 |
|---|---|---|---|
| トークン無しで Foundry を叩く | Foundry | **401 Unauthorized** | 認証情報不足（設計どおりの正常な拒否）|
| トークン有効だが RBAC 不足 | Foundry | **403 Forbidden** | 認可不足 |
| MI がランタイム無効でポリシー失敗 | APIM ゲートウェイ | **500 Internal Server Error** | バックエンド到達前にポリシーで例外 |

- **401/403** = リクエストがバックエンドまで届いて弾かれた
- **500** = バックエンドに届く前に APIM 内部（ポリシー実行時例外）で壊れた

今回は「401 ですらなく 500」だったことが、「認証の手前で何かが壊れている」と気づく手がかりになった。

---

## 8. `authentication-managed-identity` ポリシーを消しても 200 が返る理由（解決済み）

インバウンドから `authentication-managed-identity` を削除しても **200 が返る**現象を確認した。当初は反映遅延を疑ったが、コントロールプレーンを精査した結果、**反映遅延ではなく別経路で認証が成立していた**ことが判明した。

### 真因：バックエンドエンティティ自身が MI 資格情報を持っていた

バックエンド `fdry-ai-endpoint` の定義に、**インバウンドポリシーとは独立したマネージド ID 資格情報**が設定されていた。

```json
{
  "url": "https://fdry-apim-test.services.ai.azure.com/",
  "protocol": "http",
  "credentials": {
    "managedIdentity": {
      "clientId": null,                              // null = システム割り当て MI
      "resource": "https://cognitiveservices.azure.com/"
    }
  }
}
```

つまり、インバウンドポリシーで `authentication-managed-identity` を消しても、**バックエンド呼び出し時に APIM が backend の MI 資格情報で Entra トークンを取得し `Authorization: Bearer` を付与する**ため、`disableLocalAuth=true` でも 401 にならず 200 が返っていた。反映遅延ではなく、ポリシー削除は確かに適用されている（ライブのポリシー XML に該当行が無いことを確認済み）。

この挙動は、Foundry / AI サービスの API を APIM に取り込むと**バックエンドエンティティが自動構成される**ためであり、公式にも明記されている。

- 「Microsoft Foundry などの AI サービスの API をインポートすると、API Management はバックエンドエンティティを自動構成する」（[Backends in API Management](https://learn.microsoft.com/ja-jp/azure/api-management/backends#create-a-backend)）
- backend の Authorization credentials にマネージド ID を設定でき、Resource ID に `https://cognitiveservices.azure.com` を指定して backend アクセスを認可する（[Configure managed identity for authorization credentials](https://learn.microsoft.com/ja-jp/azure/api-management/backends#configure-managed-identity-for-authorization-credentials)）
- LLM API 全般の認証方式（[Authenticate and authorize access to LLM APIs by using Azure API Management](https://learn.microsoft.com/ja-jp/azure/api-management/api-management-authenticate-authorize-ai-apis)）

### まとめ：認証経路は「ポリシー」か「backend 資格情報」の二択（今回は後者が生存）

| トークンの付け方 | 実体 | 状態 |
|---|---|---|
| インバウンドポリシー `authentication-managed-identity` | ポリシーで明示的にトークン取得＆ヘッダ付与 | 削除済み |
| バックエンドエンティティの `credentials.managedIdentity` | backend 呼び出し時に APIM が自動でトークン付与 | **有効（これで通っていた）** |

両者は冗長。片方（ポリシー）を消しても、もう片方（backend 資格情報）が生きていたため 200 のままだった。どちらも MI への RBAC（`Cognitive Services OpenAI User` 等）付与が前提。

### 本当に 401 を再現するには

backend の資格情報も外す必要がある。以下で初めて Foundry が 401 を返すはず（`disableLocalAuth=true` のため）。**検証後は必ず元に戻すこと**。

```bash
# 1) backend の MI 資格情報を外す（credentials を空にする）
az rest --method patch \
  --url "https://management.azure.com/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.ApiManagement/service/apim-fdry-test/backends/fdry-ai-endpoint?api-version=2024-05-01" \
  --body '{"properties":{"credentials":{}}}'

# 2) 反映待ち後、VNet 内 VM から再テスト → 401 を期待

# 復旧: backend 資格情報を戻す（またはインバウンドポリシーに authentication-managed-identity を戻す）
az rest --method patch \
  --url ".../backends/fdry-ai-endpoint?api-version=2024-05-01" \
  --body '{"properties":{"credentials":{"managedIdentity":{"resource":"https://cognitiveservices.azure.com/"}}}}'
```

---

## 9. 一時ファイル

以下は作業用の一時ファイル。不要になれば削除可。

- `apim-identity-none.json` … `{ "identity": { "type": "None" } }`
- `apim-identity-sa.json` … `{ "identity": { "type": "SystemAssigned" } }`
- `apim-trace-id.json`, `apim-debug-body.json`, `apim-trace-howto.md` … トレース作業の成果物

---

## 10. 教訓

1. APIM の汎用 500 = ゲートウェイでのポリシー例外を疑う。**トレース（api-inspector）**で失敗ポリシーを特定する。
2. MI 再作成は **principalId が変わる**ため RBAC 再付与が必須。
3. `az apim update --set identity.type=None` は無効。**`az rest` の PATCH + body ファイル**を使う。
4. **クライアント認証（サブスクリプションキー）とバックエンド認証（Entra トークン）は別層**。混同しない。
5. コントロールプレーン（ARM 表示）とデータプレーン（ゲートウェイ実挙動）の**同期ギャップ**があり得る。
6. APIM → Foundry の MI 認証は **インバウンドポリシーだけでなく、バックエンドエンティティの資格情報でも成立する**（Foundry/AI インポート時に自動構成）。ポリシーを消しても認証が通る場合は backend 側を疑う。
