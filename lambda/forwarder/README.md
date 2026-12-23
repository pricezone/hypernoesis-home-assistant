# Alexa forwarder

Amazon sends the directives of an Alexa smart home skill only to an AWS Lambda
function. This function passes each directive unchanged to HyperNoesis
(`POST /api/v1/smarthome/alexa`) and returns its answer. HyperNoesis checks the
person's token, finds their home and asks it through the relay; the home
answers with Home Assistant's own Alexa handler.

`index.mjs` runs on Node.js 22 and has no dependencies. It keeps nothing and
logs no directive, token or answer.

| Variable | Value |
| --- | --- |
| `HYPERNOESIS_URL` | `https://www.hypernoesis.ai` |
| `HYPERNOESIS_FORWARDER_SECRET` | the forwarder secret HyperNoesis expects |

Every request carries two headers besides the directive:

- `x-hypernoesis-forwarder`: the secret;
- `x-hypernoesis-aws-region`: the region the function runs in (`AWS_REGION`,
  set by Lambda). HyperNoesis uses it on `AcceptGrant` to pick Amazon's event
  gateway for the person: `eu-west-1` → `api.eu.amazonalexa.com`,
  `us-west-2` → `api.fe.amazonalexa.com`, otherwise `api.amazonalexa.com`.

It waits 7 seconds for HyperNoesis, within the 8 seconds Alexa waits. An answer
that holds an Alexa event is returned whatever its HTTP status, since
HyperNoesis answers its own errors as `ErrorResponse` events. Anything else (no
connection, a timeout, an answer without an event, missing settings) becomes an
`ErrorResponse` of type `INTERNAL_ERROR` with the directive's `messageId`,
`correlationToken` and `endpointId`.

## Test

```sh
node --test lambda/forwarder/index.test.mjs
```

## Deploy

Alexa calls the function of the skill's region: North America `us-east-1`,
Europe and India `eu-west-1`, Far East `us-west-2`. Deploy the same code to all
three and enter each ARN as the skill's default endpoint for that region in the
Alexa developer console (**Build → Smart Home → Default endpoint**).

With the AWS CLI, once per account, create the role the function runs as:

```sh
aws iam create-role --role-name hypernoesis-alexa-forwarder \
  --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam attach-role-policy --role-name hypernoesis-alexa-forwarder \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
```

Then, from this folder, in each region (`SKILL_ID` is the skill's id,
`amzn1.ask.skill.…`; `ACCOUNT_ID` is the AWS account):

```sh
zip forwarder.zip index.mjs
for region in us-east-1 eu-west-1 us-west-2; do
  aws lambda create-function --region "$region" \
    --function-name hypernoesis-alexa-forwarder \
    --runtime nodejs22.x --architectures arm64 \
    --handler index.handler --zip-file fileb://forwarder.zip \
    --role "arn:aws:iam::$ACCOUNT_ID:role/hypernoesis-alexa-forwarder" \
    --timeout 8 --memory-size 128 \
    --environment "Variables={HYPERNOESIS_URL=https://www.hypernoesis.ai,HYPERNOESIS_FORWARDER_SECRET=$HYPERNOESIS_FORWARDER_SECRET}"
  aws lambda add-permission --region "$region" \
    --function-name hypernoesis-alexa-forwarder \
    --statement-id alexa-smart-home \
    --action lambda:InvokeFunction \
    --principal alexa-connectedhome.amazon.com \
    --event-source-token "$SKILL_ID"
done
```

Set `HYPERNOESIS_FORWARDER_SECRET` in your shell first; never commit it. To
ship a new version, zip again and run
`aws lambda update-function-code --region "$region" --function-name hypernoesis-alexa-forwarder --zip-file fileb://forwarder.zip`
in each region. To replace the secret, run
`aws lambda update-function-configuration` with the new `--environment`.
