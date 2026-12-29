# Herucchi Pipeline

[English](README.md) · [日本語](README.ja.md)

Pythonのテスト結果、Lean 4の検証結果、独立レビューの記録を **同じGitコミット** にひも付けるローカルCLIです。マージや公開は人が判断します。

`verify` → ハッシュを別に保存 → 独立レビュー → `finalize` → **人が判断**

> [!IMPORTANT]
> 信頼できるリポジトリだけで使ってください。実行環境は隔離されません。CLIはAIの呼び出し、承認、push、公開を行いません。**すべて合格しても終了コードは1** です。`status` と `action` を確認してください。

[準備](#準備) · [使い方](#使い方) · [結果の読み方](#結果の読み方) · [修正2件のレビュー記録（英語）](REVIEW.md)

## 準備

- Python 3（標準ライブラリのみ）、Git、Lean 4、`--permission` 対応のNode.jsを用意します。
- 検証対象のリポジトリ直下に `test_unit.py` と `Proof.lean` が必要です。未コミットの変更、未追跡ファイル、Gitの無視対象ファイルを残さないでください。
- 出力先にはハードリンクを作成できるファイルシステムを使います。

以下の例の `/abs/...` は実際の絶対パスに置き換えてください。`NODE` と `LEAN` は実行ファイル、`COMPASS` はpstack Compassのディレクトリです。`LEAN` は `verify` のみで使います。Compassの3ファイルは `pipeline.py` の `COMPASS_PINS` にあるSHA-256と一致する必要があります。

```sh
export NODE=/abs/node
export LEAN=/abs/lean
export COMPASS=/abs/compass
```

## 使い方

### 1. 変更を確認してコミットする

想定する開発環境はClaude Code（Opus 5.6、high）です。`verify` は対象コードを実行するため、自分で差分を読んでからコミットします。以降のコマンドは `pipeline.py` のあるディレクトリで実行します。

### 2. テストとLeanの検証を実行する

```sh
python3 pipeline.py verify --repo /abs/repo --out /abs/new-output-dir --limit 1
```

`--limit` はテスト件数の上限（1〜10）です。0件または上限超過ならテストを実行しません。スキップや想定どおりの失敗は合格に数えません。

出力先には対象リポジトリの外にある、まだ存在しないディレクトリを指定します。テスト開始前に確保するため、失敗しても次の `verify` には再利用できません。

| ファイル | 内容 |
|---|---|
| `evidence.json` | 検証結果とCompassの入出力。なければ検証は未完了です。 |
| `review-request.json` | 審査対象のコミット。`inspect` のときだけ作成します。 |

**標準出力の `evidence_sha256` を出力先とは別の場所に保存してください。** 後でファイルから計算し直すと、保存後の変更を検出できません。

### 3. 独立レビューを依頼する

外部サービスにコードを共有してよいか確認し、Antigravity（Gemini 4 Neon High）の新しいセッションで手動で依頼します。対象コミットとコードを渡し、Claudeの結論は渡しません。

> コミット `<sha>` を変更せずに独立レビューしてください。次の各項目を `pass`、`fail`、`unknown` のいずれかで理由とともに判定し、最後に総合判定を `pass` または `fail` で示してください。
>
> - `axioms`：許容できる公理だけに依存し、`sorry` を使っていないか。
> - `match`：定理はコードが保証すべき性質を表しているか。
> - `negative`：意図的に壊した例をテストまたは証明で検出できるか。

### 4. レビュー結果を記録する

結果を読み、対象リポジトリの外にJSONファイルを作成します。以下は全項目が合格した場合の例です。`revision` はコミットの完全なSHAに置き換えます。

```json
{
  "revision": "<full commit sha>",
  "provider": "antigravity",
  "model": "gemini-4-neon-high",
  "independent": true,
  "status": "pass",
  "axioms": "pass",
  "match": "pass",
  "negative": "pass"
}
```

キーはこの8個だけです。`status` は `pass` または `fail`、個別の3項目は `pass`、`fail`、`unknown` のいずれかです。確認できなかった項目は `unknown` にします。その他の値は `revision` を除いて固定です。

### 5. 証跡とレビュー結果を照合する

手順2で保存したハッシュを環境変数 `EVIDENCE_SHA256` に設定し、同じ出力先を指定します。

```sh
python3 pipeline.py finalize --repo /abs/repo --out /abs/new-output-dir \
  --receipt /abs/receipt.json --digest "$EVIDENCE_SHA256"
```

`finalize` はレビュー結果を加えてCompassを再実行し、`decision.json` を作成します。テストとLeanは再実行せず、`evidence.json` も変更しません。作業ツリーは検証時と同じコミットで、変更のない状態が必要です。結果の確定は各実行につき1回です。

### 6. 人が判断する

`human decision` は記録された検査とレビュー項目がすべて合格したという意味で、承認ではありません。`permission` は常に `unknown` です。マージや公開はこのツールの外で判断します。

## 結果の読み方

コマンドを受け付けると、標準出力にJSONを1件返します。終了コード0は使いません。

| 終了コード | `status` | 次の行動 |
|---|---|---|
| 1 | `inspect` | 失敗はありません。`action` に従い、独立レビュー、未確認項目の解消、人による判断のいずれかに進みます。 |
| 1 | `repair` | 検査・レビュー・Compassのいずれかに問題があります。修正をコミットし、新しい出力先で検証します。 |
| 2 | `error` | 実行を拒否したか、処理に失敗しました。`reason` の固定コードを確認します。 |

引数の誤りも終了コード2ですが、JSONではなく標準エラー出力に使い方が表示されます。

## 実行上限

| 項目 | 上限 |
|---|---|
| テスト件数 | `--limit` で最大10件 |
| 単体テスト全体 | 120秒 |
| Lean | 1回120秒 |
| Git・Compass | 各1回30秒 |
| レビュー結果のJSON | 4 KiB |
| `finalize` が読む証跡 | 1 MiB |

CLI自体はAIのトークンを消費しません。ClaudeとAntigravityの利用枠はそれぞれのツールで管理してください。

## 利用上の注意

- **実行環境は隔離されません。** テストとLeanは利用者の権限でファイルやネットワークにアクセスできます。環境変数の制限や無効なプロキシ設定だけでは防げません。件数超過で中止する場合も、`test_unit.py` の読み込み時にトップレベルのコードが実行されます。
- **レビュー結果は自己申告です。** 形式とコミットは照合しますが、実際の実行、モデル、独立性は証明できません。
- **ハッシュは署名ではありません。** 検証時の値を別に保存して初めて変更を検出できます。
- Compassで照合するのは3ファイルだけです。読み込み先や各ツールの実行ファイルは対象外です。
- Leanの正常終了だけでは証明の妥当性は保証されません。通常は警告をエラーとして扱うため `sorry` を検出しますが、ファイル側で設定を変更できます。公理や定理の意味は独立レビューで確認します。
- 実行ログは保存しません。原因調査にはテストやLeanを個別に実行してください。

## パイプライン自体のテスト

```sh
NODE=/abs/node LEAN=/abs/lean COMPASS=/abs/compass python3 -m unittest -v test_pipeline
```
