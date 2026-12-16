' Запуск крон-.bat СО СКРЫТЫМ окном и ожиданием завершения.
' Задачи планировщика идут как Interactive (в сессии пользователя), из-за чего .bat
' открывал видимое окно cmd и висел им весь прогон (у hh_chat это ~час: синк + loop).
' Обёртка гасит окно, не требуя смены LogonType на Password (тот запрашивал бы пароль).
'
' Run(..., 0, True) — третий аргумент ОБЯЗАТЕЛЬНО True: без ожидания wscript завершался
' сразу с кодом 0, и планировщик видел успех независимо от исхода .bat (P1.2). Теперь
' обёртка живёт весь прогон, возвращает его код через WScript.Quit и оставляет
' ExecutionTimeLimit/MultipleInstancesPolicy осмысленными.
'
' Аргумент — полный путь к .bat. Пример действия задачи:
'   wscript.exe "D:\...\cron\run_hidden.vbs" "D:\...\cron\cron_chat.bat"
If WScript.Arguments.Count = 0 Then WScript.Quit 1
Set sh = CreateObject("WScript.Shell")
rc = sh.Run("cmd /c """ & WScript.Arguments(0) & """", 0, True)
WScript.Quit rc
