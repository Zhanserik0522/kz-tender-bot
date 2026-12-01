import json
import socket
import ssl
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TelegramError(Exception):
    def __init__(self, method, code, retry_after=0, detail=None):
        super().__init__(f"{method}: {detail or f'Telegram API HTTP {code}'}")
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token):
        self.base_url = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **parameters):
        request = Request(
            self.base_url + method,
            data=json.dumps(parameters).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=40) as response:
                payload = json.load(response)
        except HTTPError as error:
            with error:
                try:
                    payload = json.load(error)
                except (ValueError, OSError):
                    raise TelegramError(method, error.code) from None
        except (URLError, OSError) as error:
            reason = error.reason if isinstance(error, URLError) else error
            if isinstance(reason, socket.gaierror):
                detail = "DNS не смог разрешить api.telegram.org"
            elif isinstance(reason, TimeoutError):
                detail = "истекло время ожидания ответа от api.telegram.org"
            elif isinstance(reason, ssl.SSLError):
                detail = "ошибка TLS при подключении к api.telegram.org"
            else:
                detail = "ошибка соединения с api.telegram.org"
            raise TelegramError(method, 0, detail=detail) from None
        except ValueError:
            raise TelegramError(method, 0, detail="ответ Telegram не в формате JSON") from None
        if not payload.get("ok"):
            raise TelegramError(
                method,
                payload.get("error_code", 0),
                payload.get("parameters", {}).get("retry_after", 0),
            )
        return payload["result"]
