Page: `Settings -> Input`

For a complete list of supported input devices, see [Supported Inputs](Supported-Inputs.md).

Inputs, such as sensors, ADC signals, or the responses of commands, measure conditions in the environment or at other locations and store them in the time-series database (InfluxDB). This database provides the measurements needed to operate [dashboard widgets](Data-Viewing.md#dashboard), [Functions](Functions.md), and other parts of AoT. Add, configure, and activate inputs to record measurements to the database and make them available throughout AoT.

### Finding a device in the add list

Clicking **Add** on the page opens a picker (**Input: Select**) that groups the supported
devices by **Purpose** (Temperature & Humidity, Air Quality, Light Level, Weather, Soil
Moisture, Water Quality, Flow, Distance & Motion, Power & Energy, Signal & Analog Input,
System Status, General Purpose (Configurable)), **Connections** and **Maker**. Choose a
device and click **Add** in the picker. Type in the search
box to filter the list: it matches the device and manufacturer name, the module name, the
interface (I2C, UART, ...), and the measurement names **in your own language** - searching
for the translated name of a measurement finds every sensor that reports it.

### Open-Meteo weather input { #open-meteo }

Most built-in weather inputs need a provider account and a free API key, and
some (KMA) only cover Korea. Open-Meteo needs neither: place the input on
the map (click the map in the input's options) and it works anywhere on
Earth, with no key required. Until you place it, a new input uses the site
location, which the Placement line in the options shows.

It also reports something most free weather sources do not: solar radiation
(W/m²), modeled with cloud cover taken into account. Without it, [Sunburn/Evening
Protection](Functions.md#nursery-mode)'s sun-scald lock falls back to a clear-sky
estimate that ignores clouds and always errs toward caution. Adding this
input switches the lock onto Open-Meteo's modeled value instead — more
accurate on average, but no longer guaranteed to only err on the safe side.

The values are a forecast model's hourly output for your coordinates, not a
measurement taken at your site. The free tier is limited to non-commercial
use (CC BY 4.0); entering a paid API key in the input's settings switches it
to Open-Meteo's commercial endpoint. Full option list: [Supported
Inputs](Supported-Inputs.md).

Open-Meteo also feeds AoT in two other, unrelated ways: as an AI knowledge
source (see [Region-agnostic built-in sources](ai/overview.md#global-sources))
and as a weather layer on the map (see [GIS Layer
Management](geo/layers.md)). This input is a third, separate path, and the
only one of the three that writes the values into the time-series database as
regular measurements.

### MQTT inputs: TLS and CA certificates { #mqtt-tls }

The MQTT inputs can connect to a broker over TLS. Turn on "Use TLS" and leave
"TLS CA Certificate" empty to trust the system's CA store, which is what a
broker with a publicly-trusted certificate (for example, Let's Encrypt) needs.
A broker with a private or self-signed certificate needs the path to that CA
file entered explicitly — without it, the connection is rejected during
certificate verification. TLS is required whenever the broker is reached over
the internet rather than a local network.

### Custom Inputs

See the [Building a Custom Input Module](https://github.com/AoT-inc/AoT/wiki/Building-a-Custom-Input-Module) Wiki page.

AoT has a custom input import system that lets you create custom inputs and make them available for use in the AoT system. Custom inputs can be uploaded and imported on the `Manage -> System Management -> User Input` page. Once imported, they become available on the `Settings -> Input` page.

If you have developed a working input module, please consider [creating a new GitHub issue](https://github.com/AoT-inc/AoT/issues/new?assignees=&labels=&template=feature-request.md&title=New%20Module) or a pull request. Your module may be included in the built-in set.

To see examples of the correct format, open the built-in modules in the directory [AoT/aot/inputs](https://github.com/AoT-inc/AoT/tree/main/aot/inputs/).

Additionally, custom input examples can be found in the directory [AoT/aot/inputs/examples](https://github.com/AoT-inc/AoT/tree/main/aot/inputs/examples).

Another GitHub repository dedicated to custom modules that are not included in the built-in set can be found at [aot-inc/AoT-custom](https://github.com/AoT-inc/AoT-custom).

### Input Commands

Input commands are functions within an input module that can be executed from the web UI. These are useful for tasks such as calibration or other functions specific to an input. By default, there is at least one action, "Measure Now" (under **Commands**), which causes the input to acquire a measurement before the next period elapses.

!!! note
    Actions can only be executed while the input is active.

### Input Actions

During each period, the input acquires a measurement and stores it in the time-series database. After the measurement is acquired, one or more [Actions](Actions.md) can be executed to extend the input's functionality. For example, an MQTT publish action can be used to publish the measurement to an MQTT server.

### Input Options

For more information about the input options, refer to the table below.

| Setting                   | Description                                                                                                                                                                                            |
|---------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Activate                  | After a sensor is configured correctly, activating it begins acquiring measurements from the sensor. Any activated Conditional Functions also begin operating.                                        |
| Deactivate                | Deactivating stops the acquisition of measurements from the sensor. Any associated Conditional Functions also stop operating.                                                                         |
| Save                      | Saves the current configuration entered in the input boxes for a particular sensor.                                                                                                                   |
| Delete                    | Deletes a particular sensor.                                                                                                                                                                          |
| Measure Now               | Forces the input to take a measurement and store it in the database.                                                                                                                                  |
| Up/Down                   | Moves a particular sensor up or down in the displayed order.                                                                                                                                          |
| Power Output              | Selects the output that powers the sensor. This enables power cycling—turning the power off and back on to resolve issues—when the sensor returns three consecutive errors. A transistor may also be used instead of a relay. |
| Location                  | Depending on the sensor in use, you must select a serial number, GPIO pin, I2C address, and so on.                                                                                                    |
| I2C Bus                   | The bus used to communicate with the I2C address.                                                                                                                                                    |
| Period (seconds)          | The time to wait before measuring the sensor again after it has been read successfully and a database entry has been created.                                                                         |
| Measurement Unit          | Selects the unit in which to store the measurement (applies only to selectable measurements).                                                                                                        |
| Pre-Output                | If an output must be activated before acquiring a measurement, specify the output number to be activated.                                                                                             |
| Pre-Output Duration (seconds) | The time the pre-output runs before a sensor measurement is taken.                                                                                                                                |
| Pre-Output During Measurement | If enabled, the pre-output remains on while the measurement is being acquired. If disabled, the pre-output turns off just before the measurement is acquired.                                      |
| Command                   | The return value of a Linux command (executed as the user 'root') becomes the measurement.                                                                                                            |
| Command Measurement       | The condition measured by the Linux command (e.g., temperature, humidity, etc.).                                                                                                                     |
| Command Unit              | The unit of the condition measured by the Linux command.                                                                                                                                             |

The table above includes only some of the options; refer to the original documentation for the complete list.
