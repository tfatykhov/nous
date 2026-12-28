package us.fatykhov.nous.companion.data

import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import us.fatykhov.nous.companion.core.Endpoint

/**
 * The configured address as OkHttp parses it, or null when OkHttp cannot.
 * Requests go through the same parser, so the origin stored at pairing and
 * the one the interceptor checks each request against always agree (an IPv6
 * literal written out in full, a host with an underscore, a non-ASCII host).
 */
object Endpoints {
    fun of(url: String): Endpoint? = url.trim().toHttpUrlOrNull()?.let { Endpoint(it.scheme, it.host, it.port) }

    /** Scheme, host and port of a typed address: a page's address copied from the browser leads to the same Nous. */
    fun address(url: String): String =
        url.trim().toHttpUrlOrNull()?.let { HttpUrl.Builder().scheme(it.scheme).host(it.host).port(it.port).build().toString().trimEnd('/') }.orEmpty()

    /** Whether a name or a password stands before the host. In a link that is only good for making it look like another address. */
    fun namesSomebody(url: String): Boolean = url.trim().toHttpUrlOrNull()?.run { username.isNotEmpty() || password.isNotEmpty() } == true
}
