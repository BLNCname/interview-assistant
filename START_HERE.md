# Начало работы

Чтобы установить Interview Assistant с нуля, скачайте `Setup.exe` со [страницы релиза 0.1.8](https://github.com/BLNCname/interview-assistant/releases/tag/v0.1.8) и запустите его. Для загрузки компонентов нужен интернет.

Если хотите запустить приложение без установки, скачайте `InterviewAssistant-0.1.8-win64-portable.zip` с той же страницы. Распакуйте весь архив и запустите `InterviewAssistant\InterviewAssistant.exe`. Контрольные суммы обоих файлов есть в `SHA256SUMS.txt`.

## Первый запуск

По умолчанию мастер скачает Whisper Base с Hugging Face и проверит распознавание речи на вашем компьютере. Переносная версия сделает это при первом запуске.

1. В **Settings → Audio** выберите устройство, в котором слышите собеседника, и свой микрофон. Если вы пропустили подготовку речи, нажмите **Detect GPU and prepare**.
2. В **Models** выберите провайдера и модель для ответов. Если нужен ключ, введите его в поле **API key / token**. [Инструкция для OpenRouter и LM Studio](README.md).
3. Нажмите **Save**, затем **Run checks**. Результаты появятся в **Diagnostics**. Когда станет доступна кнопка **Start**, нажмите её, чтобы начать сеанс.

Когда выйдет следующая стабильная версия, в окне настроек появится кнопка **Update**. Она откроет [страницу загрузки на GitHub](https://github.com/BLNCname/interview-assistant/releases/latest).

[Как работает сетевой установщик](docs/ONLINE_INSTALLER_RU.md) · [Требования к оборудованию](docs/HARDWARE_RU.md) · [Сборка из исходников](docs/BUILD_RU.md)
