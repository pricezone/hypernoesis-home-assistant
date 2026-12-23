// Alexa Smart Home skill forwarder for HyperNoesis Home Control.
//
// Amazon delivers the directives of a smart home skill only to AWS Lambda.
// This function passes each directive unchanged to HyperNoesis and returns
// its answer; HyperNoesis checks the person's token and reaches their home.
// It keeps nothing and logs no directive, token or answer.
//
// Environment:
//   HYPERNOESIS_URL                 https://www.hypernoesis.ai (https only)
//   HYPERNOESIS_FORWARDER_SECRET    the secret HyperNoesis expects
//   AWS_REGION                      set by Lambda; tells HyperNoesis which of
//                                   Amazon's event gateways serves the person

export const PATH = "/api/v1/smarthome/alexa";
// Alexa waits 8 seconds for an answer; HyperNoesis gives the home 6.
export const TIMEOUT_MS = 7000;

const UNREACHABLE = "HyperNoesis could not be reached.";
const NO_EVENT = "HyperNoesis did not answer with an Alexa event.";
const NOT_SET_UP = "The forwarder is not set up.";

export const handler = async (event) => forward(event);

export async function forward(
  event,
  { env = process.env, fetchImpl = globalThis.fetch } = {},
) {
  // The secret goes to an https address only.
  const url = httpsUrl(env.HYPERNOESIS_URL);
  if (!url) {
    console.error("HYPERNOESIS_URL is not set to an https address");
    return errorResponse(event, "INTERNAL_ERROR", NOT_SET_UP);
  }
  const secret = env.HYPERNOESIS_FORWARDER_SECRET;
  if (!secret) {
    console.error("HYPERNOESIS_FORWARDER_SECRET is not set");
    return errorResponse(event, "INTERNAL_ERROR", NOT_SET_UP);
  }
  let response;
  let answer = null;
  try {
    response = await fetchImpl(url, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "x-hypernoesis-forwarder": secret,
        "x-hypernoesis-aws-region": env.AWS_REGION ?? "",
      },
      body: JSON.stringify(event),
      // A redirect would send the secret and the directive on, perhaps to
      // http: it fails instead, as HyperNoesis never answers with one.
      redirect: "error",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    answer = await response.json();
  } catch (error) {
    const name = error?.name ?? "Error";
    if (!response || name === "TimeoutError" || name === "AbortError") {
      console.error(`HyperNoesis could not be reached: ${name}`);
      return errorResponse(event, "BRIDGE_UNREACHABLE", UNREACHABLE);
    }
    // An answer that is not JSON: no event, as below.
  }
  // An Alexa event is the answer, whatever the status: HyperNoesis answers
  // its own errors as Alexa ErrorResponse events.
  if (answer && typeof answer === "object" && answer.event) {
    return answer;
  }
  console.error(`HyperNoesis answered ${response.status} without an event`);
  return errorResponse(event, "INTERNAL_ERROR", NO_EVENT);
}

// An Alexa ErrorResponse for the directive, echoing what identifies it.
export function errorResponse(
  event,
  type = "INTERNAL_ERROR",
  message = UNREACHABLE,
) {
  const directive = event?.directive ?? {};
  const header = directive.header ?? {};
  const messageId = header.messageId ?? crypto.randomUUID();
  const isAcceptGrant =
    header.namespace === "Alexa.Authorization" && header.name === "AcceptGrant";
  if (isAcceptGrant) {
    // AcceptGrant has an error of its own, without correlation token or endpoint.
    return {
      event: {
        header: {
          namespace: "Alexa.Authorization",
          name: "ErrorResponse",
          messageId,
          payloadVersion: "3",
        },
        payload: { type: "ACCEPT_GRANT_FAILED", message },
      },
    };
  }
  const response = {
    event: {
      header: {
        namespace: "Alexa",
        name: "ErrorResponse",
        messageId,
        payloadVersion: "3",
      },
      payload: { type, message },
    },
  };
  if (header.correlationToken) {
    response.event.header.correlationToken = header.correlationToken;
  }
  if (directive.endpoint?.endpointId) {
    response.event.endpoint = { endpointId: directive.endpoint.endpointId };
  }
  return response;
}

// The address to post to, or null unless HYPERNOESIS_URL is an https URL.
function httpsUrl(base) {
  if (!base) {
    return null;
  }
  try {
    const url = new URL(`${base.replace(/\/+$/, "")}${PATH}`);
    return url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}
