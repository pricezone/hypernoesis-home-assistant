// Alexa Smart Home skill forwarder for HyperNoesis Home Control.
//
// Amazon delivers the directives of a smart home skill only to AWS Lambda.
// This function passes each directive unchanged to HyperNoesis and returns
// its answer; HyperNoesis checks the person's token and reaches their home.
// It keeps nothing and logs no directive, token or answer.
//
// Environment:
//   HYPERNOESIS_URL                 https://www.hypernoesis.ai
//   HYPERNOESIS_FORWARDER_SECRET    the secret HyperNoesis expects
//   AWS_REGION                      set by Lambda; tells HyperNoesis which of
//                                   Amazon's event gateways serves the person

export const PATH = "/api/v1/smarthome/alexa";
// Alexa waits 8 seconds for an answer.
export const TIMEOUT_MS = 7000;

export const handler = async (event) => forward(event);

export async function forward(
  event,
  { env = process.env, fetchImpl = globalThis.fetch } = {},
) {
  const base = env.HYPERNOESIS_URL;
  const secret = env.HYPERNOESIS_FORWARDER_SECRET;
  if (!base || !secret) {
    console.error("HYPERNOESIS_URL or HYPERNOESIS_FORWARDER_SECRET is not set");
    return errorResponse(event);
  }
  try {
    const response = await fetchImpl(`${base.replace(/\/+$/, "")}${PATH}`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "x-hypernoesis-forwarder": secret,
        "x-hypernoesis-aws-region": env.AWS_REGION ?? "",
      },
      body: JSON.stringify(event),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    const answer = await response.json();
    // An Alexa event is the answer, whatever the status: HyperNoesis answers
    // its own errors as Alexa ErrorResponse events.
    if (answer && typeof answer === "object" && answer.event) {
      return answer;
    }
    console.error(`HyperNoesis answered ${response.status} without an event`);
  } catch (error) {
    console.error(`HyperNoesis could not be reached: ${error?.name ?? "Error"}`);
  }
  return errorResponse(event);
}

// An Alexa ErrorResponse for the directive, echoing what identifies it.
export function errorResponse(event) {
  const directive = event?.directive ?? {};
  const header = directive.header ?? {};
  const response = {
    event: {
      header: {
        namespace: "Alexa",
        name: "ErrorResponse",
        messageId: header.messageId ?? crypto.randomUUID(),
        payloadVersion: "3",
      },
      payload: {
        type: "INTERNAL_ERROR",
        message: "HyperNoesis could not be reached.",
      },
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
