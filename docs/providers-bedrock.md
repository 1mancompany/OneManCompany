# Amazon Bedrock for company-hosted agents

Install the optional AWS clients with `uv sync --extra bedrock`. Run
`uv run --extra bedrock onemancompany-init`, select **Amazon Bedrock** or
**Amazon Bedrock Mantle**, and enter your Region and model ID. Supply a
Bedrock API key or leave the prompt empty to use your AWS credential chain.
The wizard stores the regional endpoint and model without running inference.

Choose `bedrock` for Runtime or `bedrock_mantle` for Mantle. A bare
model ID uses [Converse](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html)
on Runtime and [Chat Completions](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-chat-completions.html)
on Mantle. Enter the API prefix in the model field to choose another API.
The following examples use `us-east-1`.

| Service | API | Model setting |
| --- | --- | --- |
| Runtime | InvokeModel / InvokeModelWithResponseStream | `invoke/us.anthropic.claude-haiku-4-5-20251001-v1:0` |
| Runtime | Converse / ConverseStream | `converse/us.amazon.nova-lite-v1:0` |
| Runtime | Chat Completions | `chat/openai.gpt-oss-20b-1:0` |
| Runtime | Responses | `responses/us.openai.gpt-5.4` |
| Runtime | Messages | `messages/us.anthropic.claude-haiku-4-5-20251001-v1:0` |
| Mantle | Chat Completions | `chat/openai.gpt-oss-20b` |
| Mantle | Responses | `responses/openai.gpt-oss-20b` |
| Mantle | Messages | `messages/anthropic.claude-haiku-4-5` |

For image input on Chat Completions or Responses, try `us.openai.gpt-5.4` on Runtime or `openai.gpt-5.4` on Mantle. Keep the API prefix in the model field. Mantle automatically uses `/openai/v1` for hosted GPT-5 and GPT-6 models. GPT-OSS uses `/v1` on Mantle and accepts text only.

Both credentials work with ordinary and streamed replies. Invoke supports
Claude and Nova payloads. Use a model ID or an ARN that identifies the
family. For opaque profile ARNs, choose Converse. Select a model with the
capabilities your agent needs, such as tool use and inline images. Responses requests set
`store=false` and include the conversation history. Direct Responses calls
use the same model-specific Mantle path as the chat adapter.

Runtime GPT-OSS replies may begin with a `<reasoning>` block. Both reply
modes strip a complete block and preserve partial text on truncation.

## Manual configuration

For Runtime, add these settings to the company environment file.

```dotenv
DEFAULT_API_PROVIDER=bedrock
DEFAULT_LLM_MODEL=us.amazon.nova-lite-v1:0
AWS_REGION=us-east-1
```

For Mantle, use a model available on the selected regional route.

```dotenv
DEFAULT_API_PROVIDER=bedrock_mantle
DEFAULT_LLM_MODEL=openai.gpt-oss-20b
AWS_REGION=us-east-1
```

Set `AWS_BEARER_TOKEN_BEDROCK` for API-key access. Without a key, the
company's default Bedrock provider uses AWS credentials and SigV4. Choose
an AWS profile via `AWS_PROFILE` in the launching shell, export temporary
credentials including `AWS_SESSION_TOKEN`, or run under an IAM role.
Keep IAM credentials out of employee profiles.

An employee's API key overrides the company key. Each client keeps its own
authorization. The two providers share the company Bedrock key. For a
different Region, use a matching key and change `DEFAULT_API_BASE_URL` if
the wizard set it. Runtime uses `https://bedrock-runtime.us-east-1.amazonaws.com`.
Mantle uses `https://bedrock-mantle.us-east-1.api.aws/v1` or, for models
that require it, `https://bedrock-mantle.us-east-1.api.aws/openai/v1`.

Check that the model supports tool calls before assigning it to an agent.
Runtime has no OpenAI model-list endpoint. Connection probes and heartbeats
that use a model can incur inference charges.

## Offline tests

Run `uv run --extra bedrock pytest tests/unit/core/test_bedrock*.py`.
The coverage job installs the same extra so the AWS signing and binary
stream tests run with local fixtures. No AWS account is needed.

## Live check

With credentials configured, run one billable, synthetic request through
the agent factory. Use a surface and model from the table. The script
targets `us-east-1`. Set `BEDROCK_TEST_STREAM=0` for a regular reply or
`BEDROCK_TEST_MODE=tool` or `image` to check a supported capability.
The tool check only reads the proposed call.

```sh
BEDROCK_TEST_SURFACE=runtime-converse BEDROCK_TEST_MODEL=us.amazon.nova-lite-v1:0 \
  BEDROCK_TEST_STREAM=1 uv run --extra bedrock python -m scripts.bedrock_smoke
```
