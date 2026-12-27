"""Tests de `labels`: la traducción pura de actividad a etiqueta de cara."""

import unittest

from buddy_bridge import labels


class LabelTest(unittest.TestCase):
    def test_etiqueta_de_tool_conocida(self):
        self.assertEqual(labels.tool_label("terminal"), "usando la terminal")

    def test_tool_desconocida_es_generica(self):
        self.assertEqual(labels.tool_label("tool_inventada"), labels.GENERIC_TOOL_LABEL)

    def test_sin_tool_es_generica(self):
        self.assertEqual(labels.tool_label(None), labels.GENERIC_TOOL_LABEL)

    def test_desc_vacia_es_trabajando(self):
        self.assertEqual(labels.label_for_desc(""), "trabajando")
        self.assertEqual(labels.label_for_desc(None), "trabajando")

    def test_tool_started_muestra_la_tool(self):
        self.assertEqual(labels.label_for_desc("tool started: terminal"),
                         "usando la terminal")

    def test_tool_completed_vuelve_a_pensar(self):
        self.assertEqual(labels.label_for_desc("tool completed: terminal (5.4s)"), "pensando")

    def test_pensando_y_respondiendo(self):
        self.assertEqual(labels.label_for_desc("Thinking"), "pensando")
        self.assertEqual(labels.label_for_desc("responding"), "respondiendo")

    def test_desc_con_tool_sin_marca(self):
        self.assertEqual(labels.label_for_desc("usando execute_code"), "corriendo código")

    def test_todas_las_etiquetas_entran_en_40(self):
        for label in list(labels.TOOL_LABELS.values()) + list(labels.DESC_LABELS.values()):
            self.assertLessEqual(len(label), labels.LABEL_MAX, label)

    def test_clip_corta_largo(self):
        self.assertEqual(len(labels.clip("x" * 100)), labels.LABEL_MAX)


class SignalLabelsTest(unittest.TestCase):
    def test_kinds_conocidos(self):
        self.assertEqual(labels.signal_label("approval"), "te necesita")
        self.assertEqual(labels.signal_label("sudo"), "te pide la clave")
        self.assertEqual(labels.signal_label("clarify"), "te pregunta algo")
        self.assertEqual(labels.signal_label("elicitation"), "te pregunta algo")

    def test_kind_desconocido_o_vacio_cae_al_default(self):
        self.assertEqual(labels.signal_label("inventado"), labels.SIGNAL_KIND_DEFAULT)
        self.assertEqual(labels.signal_label(""), labels.SIGNAL_KIND_DEFAULT)
        self.assertEqual(labels.signal_label(None), labels.SIGNAL_KIND_DEFAULT)

    def test_plataforma_conocida_se_agrega(self):
        self.assertEqual(labels.signal_label("approval", "telegram"),
                         "te necesita por Telegram")
        self.assertEqual(labels.signal_label("clarify", "desktop"),
                         "te pregunta algo por el escritorio")

    def test_app_de_hermes_se_dice_la_app(self):
        # La app reporta el sistema operativo como plataforma ("ios"/"android").
        for platform in ("ios", "android", "mobile"):
            self.assertEqual(labels.signal_label("approval", platform),
                             "te necesita por la app")

    def test_plataforma_desconocida_se_ignora(self):
        self.assertEqual(labels.signal_label("approval", "telegram_web"),
                         "te necesita")
        self.assertEqual(labels.signal_label("approval", "  "), "te necesita")

    def test_contador_solo_si_hay_mas_de_una(self):
        self.assertEqual(labels.signal_label("approval", count=1), "te necesita")
        self.assertEqual(labels.signal_label("approval", count=2), "te necesita ×2")
        self.assertEqual(labels.signal_label("clarify", "desktop", 2),
                         "te pregunta algo por el escritorio ×2")

    def test_todas_las_combinaciones_entran_en_40(self):
        # kind × plataforma × contador (1..12): ninguna combinación puede pasarse
        # del ancho de la placa ni perder el contador por el recorte.
        for kind in list(labels.SIGNAL_KIND_LABELS) + ["", "desconocido"]:
            for platform in list(labels.SIGNAL_PLATFORM_LABELS) + ["", "otra"]:
                for count in range(1, 13):
                    label = labels.signal_label(kind, platform, count)
                    self.assertLessEqual(len(label), labels.LABEL_MAX, label)
                    if count > 1:
                        self.assertIn(f"×{count}", label, label)


if __name__ == "__main__":
    unittest.main()
