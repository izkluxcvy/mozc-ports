mozc_library(server_launcher.cc DEPENDS mozc::protocol::protocol absl::log mozc::ipc::ipc mozc::ipc::named_event mozc::base::system_util mozc::base::vlog mozc::base::process mozc::base::const mozc::base::file_stream mozc::base::file_util absl::strings absl::time)
mozc_library(client.cc DEPENDS mozc::client::server_launcher mozc::client::client_impl)
mozc_library(character_renderability.cc DEPENDS
    mozc::protocol::protocol)
mozc_library(client_impl.cc DEPENDS
    absl::check
    absl::log
    absl::strings
    absl::time
    mozc::base::const
    mozc::base::file_stream
    mozc::base::file_util
    mozc::base::process
    mozc::base::run_level
    mozc::base::system_util
    mozc::base::version
    mozc::base::vlog
    mozc::client::character_renderability
    mozc::client::server_launcher
    mozc::composer::composer
    mozc::config::config_handler
    mozc::ipc::ipc
    mozc::protocol::protocol
    mozc::session::key_info_util)
mozc_library(user_dictionary/user_dictionary_storage.cc DEPENDS
    absl::check
    absl::log
    absl::random_random
    absl::status
    absl::statusor
    absl::str_format
    absl::strings
    mozc::base::file_stream
    mozc::base::file_util
    mozc::base::process_mutex
    mozc::dictionary::user_dictionary_util
    mozc::dictionary::user_pos
    mozc::protocol::protocol)
mozc_library(user_dictionary/user_dictionary_importer.cc DEPENDS
    absl::check
    absl::core_headers
    absl::flat_hash_map
    absl::flat_hash_set
    absl::hash
    absl::log
    absl::no_destructor
    absl::status
    absl::statusor
    absl::strings
    mozc::base::hash
    mozc::base::mmap
    mozc::base::number_util
    mozc::base::strings
    mozc::base::util
    mozc::base::vlog
    mozc::client::user_dictionary::user_dictionary_storage
    mozc::dictionary::user_dictionary_util
    mozc::protocol::protocol)
add_dependencies(client-user_dictionary-user_dictionary_importer pos_map)
target_include_directories(client-user_dictionary-user_dictionary_importer PRIVATE ${PROJECT_BINARY_DIR})
