import { describe, expect, it } from "vitest";

import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";

// The link sits next to both the "Not configured" badge and the managed badge of
// the fleet Ticketing row (#5153), so it reads as an instruction in every
// language, never as a past participle ("Défini", "Definido") that contradicts
// "Not configured". es keeps "Configuración" for Settings, as everywhere else.
const KEY = "Set in CTEM settings > Response > Ticketing targets";

describe("ticketing targets link copy", () => {
  it("pins the imperative wording in every catalog", () => {
    expect((en as Record<string, string>)[KEY]).toBe("Set in CTEM settings > Response > Ticketing targets");
    expect((fr as Record<string, string>)[KEY]).toBe("Configurer dans Paramètres CTEM > Réponse > Cibles de ticketing");
    expect((es as Record<string, string>)[KEY]).toBe(
      "Configurar en Configuración de CTEM > Respuesta > Destinos de tickets",
    );
    expect((ja as Record<string, string>)[KEY]).toBe("CTEM 設定 > 回答 > チケット送信先で設定");
  });
});
