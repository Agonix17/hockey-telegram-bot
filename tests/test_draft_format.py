import unittest

from draft_format import parse_draft_message, render_draft_message


class DraftFormatTests(unittest.TestCase):
    def test_separates_post_editor_note_and_source(self):
        raw = (
            "📝 ЧЕРНОВИК\n\n"
            "Алексей Дементьев считает, что игрок может перейти в другую команду.\n\n"
            "Заметка редактору: Точная цитата не подтверждена.\n"
            "Проверь формулировку перед публикацией.\n"
            "Источник: https://example.com/news"
        )
        self.assertEqual(
            parse_draft_message(raw),
            (
                "Алексей Дементьев считает, что игрок может перейти в другую команду.",
                "Точная цитата не подтверждена.\nПроверь формулировку перед публикацией.",
                "https://example.com/news",
            ),
        )

    def test_handles_message_without_note_or_source(self):
        self.assertEqual(
            parse_draft_message("📝 ЧЕРНОВИК\n\nОдин короткий пост."),
            ("Один короткий пост.", "", ""),
        )

    def test_handles_source_without_emoji(self):
        self.assertEqual(
            parse_draft_message("📝 ЧЕРНОВИК\n\nПост.\n\nИсточник: https://example.com"),
            ("Пост.", "", "https://example.com"),
        )

    def test_render_parse_round_trip(self):
        rendered = render_draft_message(
            "Текст поста.", "Служебная заметка.\nВторая строка.", "https://example.com"
        )
        self.assertEqual(
            parse_draft_message(rendered),
            ("Текст поста.", "Служебная заметка.\nВторая строка.", "https://example.com"),
        )


if __name__ == "__main__":
    unittest.main()
