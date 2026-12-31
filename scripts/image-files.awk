# Next ships a JS adapter even without the optional native image packages.
$1 !~ /^l/ && tolower($0) ~ /sharp|libvips|@img/ {
    if ($1 ~ /^-/ && $NF ~ /\/node_modules\/next\/dist\/server\/image-optimizer\/sharp\.js$/) {
        prefix = substr($0, 1, length($0) - length("sharp.js"))
        if (tolower(prefix) !~ /sharp|libvips|@img/) next
    }
    print $NF
}
