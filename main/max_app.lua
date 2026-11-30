--- Интеграция «Квадрок» с MAX Mini Apps (WebApp SDK).
---
--- Мост к SDK живёт в HTML-шаблоне (web/engine_template.html): объект
--- window.KvadrokMAX. Lua общается с ним через html5.run — единственный
--- доступный из Defold способ выполнить JS в браузере. Обмен односторонний
--- по инициативе игры:
---
---   * команды   — M.ready(), M.haptic(), M.set_closing_confirmation(),
---                 M.close(), M.open_link();
---   * события   — очередь внутри моста, которую забирает M.poll():
---                 init (тема системы), resize/viewport, нажатие нативной
---                 кнопки «назад».
---
--- Модуль безопасен вне браузера (десктоп, Android, тесты): если html5 или
--- моста нет, все функции превращаются в no-op и возвращают false/nil.
---
--- ВАЖНО. MAX требует, чтобы мини-приложение сообщило о готовности методом
--- WebApp.ready() — иначе интерфейс мессенджера не снимет загрузку. Мост
--- вызывает ready() сам при инициализации, а игра дополнительно дёргает
--- M.ready() после первого кадра.

local M = {}

--- Имя глобального объекта моста в window.
M.BRIDGE = "KvadrokMAX"

--- Максимум событий, забираемых за один poll (защита от разбухания JSON).
M.MAX_EVENTS = 32

--- Состояние: доступен ли SDK MAX и был ли уже выполнен init.
local state = {
	available = false,
	inited = false,
	theme = nil,
}

local function has_html5()
	return type(html5) == "table" and type(html5.run) == "function"
end

--- Выполняет JS и возвращает результат строкой (или nil).
--- html5.run синхронный и всегда отдаёт строку, но в разных сборках движка
--- (и при ошибке в JS) поведение отличается — поэтому pcall и проверка типа.
local function eval(code)
	if not has_html5() then
		return nil
	end
	local ok, value = pcall(html5.run, code)
	if not ok then
		return nil
	end
	if type(value) == "string" then
		return value
	end
	return nil
end

--- Экранирование строки для вставки в JS-литерал в одинарных кавычках.
local function js_string(value)
	value = tostring(value or "")
	value = value:gsub("\\", "\\\\")
	value = value:gsub("'", "\\'")
	value = value:gsub("\r", "\\r")
	value = value:gsub("\n", "\\n")
	return "'" .. value .. "'"
end

--- Есть ли вообще возможность общаться с браузером (модуль html5).
--- Вне HTML5 опрашивать нечего, и тратить кадры на html5.run нельзя.
function M.pollable()
	return has_html5()
end

--- Доступен ли SDK MAX (мини-приложение открыто внутри мессенджера).
--- Результат кэшируется после первого успешного определения.
function M.is_available()
	if state.available then
		return true
	end
	local result = eval("(window." .. M.BRIDGE .. " && window." .. M.BRIDGE .. ".isAvailable()) ? '1' : '0'")
	return result == "1"
end

--- Инициализация мини-приложения: ready(), портретная ориентация, отключение
--- вертикальных свайпов, подписка на нативную кнопку «назад».
--- Возвращает true, если SDK доступен.
function M.init()
	if state.inited then
		return state.available
	end
	state.inited = true

	local result = eval("(window." .. M.BRIDGE .. " && window." .. M.BRIDGE .. ".init()) ? '1' : '0'")
	state.available = (result == "1")
	return state.available
end

--- Сообщает MAX, что игра готова показывать интерфейс (WebApp.ready()).
--- Мост вызывает ready() при init(); повторный вызов безопасен, поэтому
--- игра подтверждает готовность после первого отрисованного кадра.
function M.ready()
	if not M.is_available() then
		return false
	end
	return eval("(window." .. M.BRIDGE .. " && window." .. M.BRIDGE ..
		".init()) ? '1' : '0'") == "1"
end

--- Тактильная отдача. kind: "light", "medium", "heavy", "rigid", "soft",
--- "success", "warning", "error", "selection".
--- Возвращает true, если вызов ушёл в SDK (вне MAX — false).
function M.haptic(kind)
	if not M.is_available() then
		return false
	end
	local result = eval("(window." .. M.BRIDGE .. " && window." .. M.BRIDGE ..
		".haptic(" .. js_string(kind or "light") .. ")) ? '1' : '0'")
	return result == "1"
end

--- Включает или выключает подтверждение закрытия мини-приложения.
--- Полезно включать во время партии, чтобы случайный свайп не терял прогресс.
function M.set_closing_confirmation(enabled)
	if not M.is_available() then
		return false
	end
	local arg = enabled and "true" or "false"
	local result = eval("(window." .. M.BRIDGE .. " && window." .. M.BRIDGE ..
		".setClosingConfirmation(" .. arg .. ")) ? '1' : '0'")
	return result == "1"
end

--- Закрывает мини-приложение средствами MAX (WebApp.close()).
function M.close()
	if not M.is_available() then
		return false
	end
	local result = eval("(window." .. M.BRIDGE .. " && window." .. M.BRIDGE .. ".close()) ? '1' : '0'")
	return result == "1"
end

--- Открывает внешнюю ссылку: в MAX — через WebApp.openLink(), иначе — новой
--- вкладкой браузера.
function M.open_link(url)
	if not url or url == "" then
		return false
	end
	local result = eval("(window." .. M.BRIDGE .. " && window." .. M.BRIDGE ..
		".openLink(" .. js_string(url) .. ")) ? '1' : '0'")
	return result == "1"
end

--- Системная тема оформления ("dark" или "light") либо nil вне MAX.
--- Источник — prefers-color-scheme браузера/системы.
function M.system_theme()
	local result = eval("(window." .. M.BRIDGE .. " && window." .. M.BRIDGE ..
		".systemTheme()) || 'dark'")
	if result == "light" or result == "dark" then
		return result
	end
	return nil
end

--- Сохранённая в state тема, полученная из события init.
function M.initial_theme()
	return state.theme
end

--- Разбирает очередь событий моста.
--- Формат (см. web/engine_template.html):
---   init:<тема>
---   resize:<w>:<h>:<top>:<bottom>:<left>:<right>
---   back
--- События разделены точкой с запятой.
--- Возвращает массив таблиц { type = ..., ... }.
local function parse_events(text)
	local events = {}
	if type(text) ~= "string" or text == "" then
		return events
	end

	for chunk in text:gmatch("[^;]+") do
		local fields = {}
		for field in chunk:gmatch("[^:]+") do
			fields[#fields + 1] = field
		end

		local kind = fields[1]
		if kind == "init" then
			events[#events + 1] = { type = "init", theme = fields[2] }
		elseif kind == "resize" then
			events[#events + 1] = {
				type = "resize",
				w = tonumber(fields[2]),
				h = tonumber(fields[3]),
				top = tonumber(fields[4]),
				bottom = tonumber(fields[5]),
				left = tonumber(fields[6]),
				right = tonumber(fields[7]),
			}
		elseif kind == "back" then
			events[#events + 1] = { type = "back" }
		end
	end
	return events
end

--- Забирает накопленные события из моста.
--- Возвращает массив таблиц; каждое событие имеет поле type:
---   init   — { theme = "dark"|"light" }  мини-приложение инициализировано;
---   resize — { w, h, top, bottom, left, right } изменился видимый размер;
---   back   — нажата нативная кнопка «назад».
function M.poll()
	if not has_html5() then
		return {}
	end
	local text = eval("(window." .. M.BRIDGE .. " && window." .. M.BRIDGE .. ".poll()) || ''")
	local events = parse_events(text)
	if #events > M.MAX_EVENTS then
		local trimmed = {}
		for i = 1, M.MAX_EVENTS do
			trimmed[i] = events[i]
		end
		events = trimmed
	end
	for i = 1, #events do
		if events[i].type == "init" then
			state.available = true
			if events[i].theme == "light" or events[i].theme == "dark" then
				state.theme = events[i].theme
			end
		end
	end
	return events
end

--- Сбрасывает кэш состояния (для тестов и после перезагрузки страницы).
function M.reset()
	state.available = false
	state.inited = false
	state.theme = nil
end

return M
