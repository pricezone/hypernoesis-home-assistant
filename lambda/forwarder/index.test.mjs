// Tests of the forwarder: node --test lambda/forwarder/index.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

import { PATH, TIMEOUT_MS, forward } from "./index.mjs";

const ENV = {
  HYPERNOESIS_URL: "https://hypernoesis.test/",
  HYPERNOESIS_FORWARDER_SECRET: "forwarder-secret",
  AWS_REGION: "eu-west-1",
};

const DIRECTIVE = {
  directive: {
    header: {
      namespace: "Alexa.PowerController",
      name: "TurnOn",
      messageId: "message-1",
      correlationToken: "correlation-1",
      payloadVersion: "3",
    },
    endpoint: {
      scope: { type: "BearerToken", token: "person-token" },
      endpointId: "light#kitchen",
      cookie: {},
    },
    payload: {},
  },
};

const ANSWER = {
  event: {
    header: { namespace: "Alexa", name: "Response", messageId: "m-2" },
    payload: {},
  },
};

function answering(status, body) {
  const requests = [];
  const fetchImpl = async (url, init) => {
    requests.push({ url, init });
    return new Response(JSON.stringify(body), { status });
  };
  return { requests, fetchImpl };
}

function assertInternalError(answer) {
  assert.deepEqual(answer, {
    event: {
      header: {
        namespace: "Alexa",
        name: "ErrorResponse",
        messageId: "message-1",
        payloadVersion: "3",
        correlationToken: "correlation-1",
      },
      endpoint: { endpointId: "light#kitchen" },
      payload: {
        type: "INTERNAL_ERROR",
        message: "HyperNoesis could not be reached.",
      },
    },
  });
}

test("passes the directive on and returns the answer", async () => {
  const { requests, fetchImpl } = answering(200, ANSWER);

  const answer = await forward(DIRECTIVE, { env: ENV, fetchImpl });

  assert.deepEqual(answer, ANSWER);
  assert.equal(requests.length, 1);
  const [{ url, init }] = requests;
  assert.equal(url, `https://hypernoesis.test${PATH}`);
  assert.equal(init.method, "POST");
  assert.equal(init.headers["x-hypernoesis-forwarder"], "forwarder-secret");
  assert.equal(init.headers["x-hypernoesis-aws-region"], "eu-west-1");
  assert.equal(init.headers["content-type"], "application/json");
  assert.deepEqual(JSON.parse(init.body), DIRECTIVE);
  assert.ok(init.signal instanceof AbortSignal);
});

test("returns an error event of HyperNoesis whatever its status", async () => {
  const refusal = {
    event: {
      header: { namespace: "Alexa", name: "ErrorResponse", messageId: "m-3" },
      payload: { type: "INVALID_AUTHORIZATION_CREDENTIAL", message: "No." },
    },
  };
  const { fetchImpl } = answering(401, refusal);

  assert.deepEqual(await forward(DIRECTIVE, { env: ENV, fetchImpl }), refusal);
});

test("answers INTERNAL_ERROR when HyperNoesis cannot be reached", async () => {
  const fetchImpl = async () => {
    throw new TypeError("fetch failed");
  };

  assertInternalError(await forward(DIRECTIVE, { env: ENV, fetchImpl }));
});

test("answers INTERNAL_ERROR after the timeout", async () => {
  assert.ok(TIMEOUT_MS < 8000);
  const fetchImpl = async () => {
    throw new DOMException("The operation was aborted.", "TimeoutError");
  };

  assertInternalError(await forward(DIRECTIVE, { env: ENV, fetchImpl }));
});

test("answers INTERNAL_ERROR for an answer that is not an event", async () => {
  for (const [status, body] of [
    [502, { code: "bad_gateway" }],
    [200, null],
  ]) {
    const { fetchImpl } = answering(status, body);
    assertInternalError(await forward(DIRECTIVE, { env: ENV, fetchImpl }));
  }
  const notJson = async () => new Response("<html>", { status: 502 });
  assertInternalError(await forward(DIRECTIVE, { env: ENV, fetchImpl: notJson }));
});

test("answers INTERNAL_ERROR without its settings", async () => {
  const { requests, fetchImpl } = answering(200, ANSWER);

  assertInternalError(
    await forward(DIRECTIVE, {
      env: { HYPERNOESIS_URL: ENV.HYPERNOESIS_URL },
      fetchImpl,
    }),
  );
  assert.equal(requests.length, 0);
});

test("an error for a directive without an endpoint", async () => {
  const fetchImpl = async () => {
    throw new TypeError("fetch failed");
  };
  const discovery = {
    directive: {
      header: { namespace: "Alexa.Discovery", name: "Discover", messageId: "m-4" },
      payload: { scope: { type: "BearerToken", token: "person-token" } },
    },
  };

  const answer = await forward(discovery, { env: ENV, fetchImpl });

  assert.equal(answer.event.header.messageId, "m-4");
  assert.equal(answer.event.header.correlationToken, undefined);
  assert.equal(answer.event.endpoint, undefined);
  assert.equal(answer.event.payload.type, "INTERNAL_ERROR");
});
