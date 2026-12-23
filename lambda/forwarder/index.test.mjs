// Tests of the forwarder: node --test lambda/forwarder/index.test.mjs
import assert from "node:assert/strict";
import http from "node:http";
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

function assertError(answer, type) {
  const { message, ...payload } = answer.event.payload;
  assert.equal(typeof message, "string");
  assert.ok(message.length > 0);
  assert.deepEqual(
    { event: { ...answer.event, payload } },
    {
      event: {
        header: {
          namespace: "Alexa",
          name: "ErrorResponse",
          messageId: "message-1",
          payloadVersion: "3",
          correlationToken: "correlation-1",
        },
        endpoint: { endpointId: "light#kitchen" },
        payload: { type },
      },
    },
  );
}

const unreachable = async () => {
  throw new TypeError("fetch failed");
};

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
  assert.equal(init.redirect, "error");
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

test("answers BRIDGE_UNREACHABLE when HyperNoesis cannot be reached", async () => {
  assertError(
    await forward(DIRECTIVE, { env: ENV, fetchImpl: unreachable }),
    "BRIDGE_UNREACHABLE",
  );
});

test("answers BRIDGE_UNREACHABLE after the timeout", async () => {
  // HyperNoesis gives the home 6 seconds; Alexa waits 8.
  assert.ok(TIMEOUT_MS > 6000 && TIMEOUT_MS < 8000);
  const timedOut = async () => {
    throw new DOMException("The operation was aborted.", "TimeoutError");
  };
  assertError(
    await forward(DIRECTIVE, { env: ENV, fetchImpl: timedOut }),
    "BRIDGE_UNREACHABLE",
  );

  // Also when the time runs out while the answer is read.
  const slowBody = async () => ({
    status: 200,
    json: async () => {
      throw new DOMException("The operation was aborted.", "TimeoutError");
    },
  });
  assertError(
    await forward(DIRECTIVE, { env: ENV, fetchImpl: slowBody }),
    "BRIDGE_UNREACHABLE",
  );
});

test("answers INTERNAL_ERROR for an answer that is not an event", async () => {
  for (const [status, body] of [
    [502, { code: "bad_gateway" }],
    [200, null],
  ]) {
    const { fetchImpl } = answering(status, body);
    assertError(await forward(DIRECTIVE, { env: ENV, fetchImpl }), "INTERNAL_ERROR");
  }
  const notJson = async () => new Response("<html>", { status: 502 });
  assertError(
    await forward(DIRECTIVE, { env: ENV, fetchImpl: notJson }),
    "INTERNAL_ERROR",
  );
});

test("answers INTERNAL_ERROR without its settings", async () => {
  const { requests, fetchImpl } = answering(200, ANSWER);

  for (const env of [
    { HYPERNOESIS_URL: ENV.HYPERNOESIS_URL },
    { HYPERNOESIS_FORWARDER_SECRET: ENV.HYPERNOESIS_FORWARDER_SECRET },
  ]) {
    assertError(await forward(DIRECTIVE, { env, fetchImpl }), "INTERNAL_ERROR");
  }
  assert.equal(requests.length, 0);
});

test("never sends the secret to an address that is not https", async () => {
  const { requests, fetchImpl } = answering(200, ANSWER);

  for (const url of ["http://hypernoesis.test", "hypernoesis.test", "ftp://x.test"]) {
    assertError(
      await forward(DIRECTIVE, { env: { ...ENV, HYPERNOESIS_URL: url }, fetchImpl }),
      "INTERNAL_ERROR",
    );
  }
  assert.equal(requests.length, 0);
});

test("an error for a directive without an endpoint", async () => {
  const discovery = {
    directive: {
      header: { namespace: "Alexa.Discovery", name: "Discover", messageId: "m-4" },
      payload: { scope: { type: "BearerToken", token: "person-token" } },
    },
  };

  const answer = await forward(discovery, { env: ENV, fetchImpl: unreachable });

  assert.equal(answer.event.header.messageId, "m-4");
  assert.equal(answer.event.header.correlationToken, undefined);
  assert.equal(answer.event.endpoint, undefined);
  assert.equal(answer.event.payload.type, "BRIDGE_UNREACHABLE");
});

test("a failed AcceptGrant answers ACCEPT_GRANT_FAILED", async () => {
  const acceptGrant = {
    directive: {
      header: {
        namespace: "Alexa.Authorization",
        name: "AcceptGrant",
        messageId: "m-5",
        payloadVersion: "3",
      },
      payload: {
        grant: { type: "OAuth2.AuthorizationCode", code: "code-1" },
        grantee: { type: "BearerToken", token: "person-token" },
      },
    },
  };
  const notAnEvent = answering(502, { code: "bad_gateway" }).fetchImpl;

  for (const [env, fetchImpl] of [
    [ENV, unreachable],
    [ENV, notAnEvent],
    [{ ...ENV, HYPERNOESIS_FORWARDER_SECRET: "" }, notAnEvent],
  ]) {
    const answer = await forward(acceptGrant, { env, fetchImpl });
    const { message, ...payload } = answer.event.payload;
    assert.equal(typeof message, "string");
    assert.deepEqual(
      { event: { ...answer.event, payload } },
      {
        event: {
          header: {
            namespace: "Alexa.Authorization",
            name: "ErrorResponse",
            messageId: "m-5",
            payloadVersion: "3",
          },
          payload: { type: "ACCEPT_GRANT_FAILED" },
        },
      },
    );
  }
});

test("never follows a redirect, so nothing goes out in plain text", async () => {
  const reached = [];
  const plain = http.createServer((request, response) => {
    reached.push(request.headers["x-hypernoesis-forwarder"] ?? null);
    response.setHeader("content-type", "application/json");
    response.end(JSON.stringify(ANSWER));
  });
  let status = 307;
  const redirecting = http.createServer((request, response) => {
    response.statusCode = status;
    response.setHeader("location", `http://127.0.0.1:${plain.address().port}/x`);
    response.end();
  });
  await listen(plain);
  await listen(redirecting);
  const inits = [];
  // The https address passes the check; the request goes to the local server.
  const fetchImpl = (url, init) => {
    inits.push(init);
    return fetch(`http://127.0.0.1:${redirecting.address().port}${PATH}`, init);
  };
  try {
    for (status of [301, 302, 303, 307, 308]) {
      assertError(
        await forward(DIRECTIVE, { env: ENV, fetchImpl }),
        "BRIDGE_UNREACHABLE",
      );
    }
  } finally {
    for (const server of [plain, redirecting]) {
      server.closeAllConnections();
      server.close();
    }
  }
  assert.deepEqual(reached, []);
  assert.equal(inits.length, 5);
});

function listen(server) {
  return new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
}
