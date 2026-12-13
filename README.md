# Bambu spool sync

Автоматично зменшує залишок котушок у **Filament Library** Bambu Lab після кожного друку. Це працює і для сторонніх котушок, і для AMS Lite. Залишок видно в Bambu Handy і Bambu Studio.

## Як це працює

1. Програма слухає принтер через хмарний MQTT Bambu.
2. Коли друк завершено або зупинено, вона бере з історії друків, скільки грамів пішло з кожного слота.
3. Для кожного слота знаходить котушку з бібліотеки, прив'язану до цього принтера і слота. Цей зв'язок з'являється, коли в Bambu Handy вибираєш котушку з бібліотеки для слота.
4. Звіряє колір і тип пластику. Якщо вони не збігаються, нічого не списує і пише в Telegram.
5. Записує новий залишок у бібліотеку.

Кожен друк обробляється один раз (стан зберігається у `state.json`). Після обриву зв'язку чи перезапуску програма підтягує пропущені друки з історії. Для зупиненого друку списується лише та частина, яку встигло надрукувати. Дробові грами накопичуються, тож не губляться на округленні.

**Обмеження:** API Bambu неофіційне і може змінитися. Друки з флешки без хмари в історію не потрапляють. Грами беруться з розрахунку слайсера, тож раз на котушку варто її зважити і поправити залишок у Bambu Handy.

## Команди

| Команда | Що робить |
| --- | --- |
| `python3 spool_sync.py login` | вхід у Bambu (з кодом із листа), токен зберігається локально |
| `python3 spool_sync.py telegram` | підключення повідомлень у Telegram |
| `python3 spool_sync.py simulate 10` | показує, що було б списано за останні 10 друків, **нічого не записує** |
| `python3 spool_sync.py run --dry-run` | служба в тестовому режимі: лише повідомляє |
| `python3 spool_sync.py run` | служба зі справжнім списанням |

Потрібен Python 3 і `paho-mqtt`.

## Сервер (безкоштовна віртуальна машина Google)

У Cloud Shell:

```bash
gcloud config set project ТВІЙ_PROJECT_ID
gcloud services enable compute.googleapis.com
gcloud compute instances create spool-sync --zone=us-central1-a --machine-type=e2-micro \
  --image-family=debian-12 --image-project=debian-cloud --boot-disk-size=10GB --boot-disk-type=pd-standard
gcloud compute ssh spool-sync --zone=us-central1-a
```

На машині:

```bash
curl -sL https://raw.githubusercontent.com/semenchukvit/bambu-spool-sync/main/deploy/install.sh | sudo bash
spool-sync login
spool-sync telegram
sudo systemctl restart spool-sync
```

Служба стартує в тестовому режимі. Щоб увімкнути справжнє списання:

```bash
echo 'ARGS=' | sudo tee /etc/default/spool-sync && sudo systemctl restart spool-sync
```

Журнал: `sudo journalctl -u spool-sync -f`. Оновити код: ще раз запустити рядок з `install.sh`.
