package us.fatykhov.nous.companion.core

import kotlin.test.Test
import kotlin.test.assertEquals

class WithUnitTest {
    @Test fun the_sign_of_a_currency_stands_before_the_number_every_other_unit_behind_it() {
        for ((value, unit, text) in listOf(
            Triple("920", "€", "€920"), Triple("-5", "€", "-€5"), Triple("−5", "€", "−€5"), Triple("+18", "€", "+€18"),
            Triple("1,840.50", "\$", "\$1,840.50"), Triple("1.2k", "US\$", "US\$1.2k"),
            Triple("214", "kWh", "214 kWh"), Triple("920", "EUR", "920 EUR"), Triple("0.3", "€/kWh", "0.3 €/kWh"),
            Triple("12", "%", "12%"), Triple("21", "°C", "21°C"), Triple("64", "", "64"), Triple("n/a", "€", "n/a €"),
        )) assertEquals(text, Figure.withUnit(value, unit))
    }
}
