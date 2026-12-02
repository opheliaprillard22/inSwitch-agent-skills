// Formatting for CodeCarbon results (agent machine only; the LLM calls run
// on OpenAI's servers and are not included).

export const EMISSIONS_SCOPE_NOTE =
  "Measured with CodeCarbon on the agent's own machine. Does not include the LLM calls, which run on OpenAI's servers.";

/** kg CO2eq -> "0.42 mg CO₂e", picking a readable unit. */
export const formatEmissions = (kg: number | null | undefined): string => {
  if (kg === null || kg === undefined || !Number.isFinite(kg)) return '—';
  const grams = kg * 1000;
  const units: Array<[number, string]> = [
    [1000, 'kg'],
    [1, 'g'],
    [1e-3, 'mg'],
    [1e-6, 'µg']
  ];
  for (const [scale, unit] of units) {
    if (Math.abs(grams) >= scale || unit === 'µg') {
      const value = grams / scale;
      const digits = value >= 100 ? 0 : value >= 10 ? 1 : 2;
      return `${value.toFixed(digits)} ${unit} CO₂e`;
    }
  }
  return '—';
};
